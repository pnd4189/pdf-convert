"""Completion bookkeeping for folder batches.

Guards two defects observed on the live Nam-phái corpus:

* a driver deciding completion from a slugified filename recognised 13 of 62
  finished documents and would have re-converted 49;
* a driver deciding completion from output *file count* accepted 22 of those 62
  as done when they were short — one book kept 4 pages of 86 — because its
  splitter had produced the expected number of files.

So the cases below are mostly about refusing completion, not granting it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.batch_manifest import (  # noqa: E402
    COVERAGE_FLOOR,
    MANIFEST_NAME,
    ManifestError,
    adopt_existing_outputs,
    coverage_ok,
    covered_pages,
    document_number,
    find_outputs,
    is_complete,
    is_conversion_output,
    load,
    output_page_count,
    quarantine,
    record,
)

DIGEST = "a" * 64


def write_output(directory: Path, name: str, pages: int) -> str:
    """Write a conversion output carrying a declared page count."""
    payload = {"metadata": {"total_pages": pages, "total_chunks": pages * 3},
               "split_level": [{"page": i} for i in range(pages)]}
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")
    return name


# ---------------------------------------------------------------- identity

@pytest.mark.parametrize("name,expected", [
    ("001 - Tam Hợp Phái quyển 1.pdf", "001"),
    ("102 - TỬ VÂN - ĐÀM ĐẨU SỐ.pdf", "102"),
    ("069 - TV_chan_thuyen.pdf", "069"),
    ("  013 - CACH-XEM-HAN-HANG-NAM.pdf", "013"),
    ("no-number.pdf", None),
    ("12 - too short.pdf", None),
    ("1234 - too long.pdf", None),
])
def test_document_number_extraction(name, expected):
    assert document_number(name) == expected


@pytest.mark.parametrize("name,expected", [
    ("028-book-abc.json", True),
    ("028-book-abc.provenance.json", False),
    ("672-legacy.quality.json", False),
    ("batch-manifest.json", True),
    ("notes.txt", False),
])
def test_conversion_output_classification(name, expected):
    assert is_conversion_output(name) is expected


# ---------------------------------------------------------------- coverage

def test_page_count_from_metadata(tmp_path):
    write_output(tmp_path, "x.json", 201)
    assert output_page_count(tmp_path / "x.json") == 201


def test_page_count_falls_back_to_split_level(tmp_path):
    (tmp_path / "x.json").write_text(json.dumps({"split_level": [1, 2, 3]}), encoding="utf-8")
    assert output_page_count(tmp_path / "x.json") == 3


def test_page_count_of_unreadable_output_is_zero(tmp_path):
    (tmp_path / "x.json").write_text("not json", encoding="utf-8")
    assert output_page_count(tmp_path / "x.json") == 0
    assert output_page_count(tmp_path / "absent.json") == 0


def test_coverage_allows_small_blank_page_gap():
    assert coverage_ok(197, 201)          # merged output drops blank pages
    assert not coverage_ok(150, 201)      # the real 006 truncation
    assert not coverage_ok(4, 86)         # the real 009 truncation
    assert not coverage_ok(0, 0)          # unknown source length proves nothing


def test_covered_pages_sums_parts(tmp_path):
    names = [write_output(tmp_path, "069-part1.json", 161),
             write_output(tmp_path, "069-part2.json", 161)]
    assert covered_pages(tmp_path, names) == 322


# ---------------------------------------------------------------- recording

def test_record_then_complete(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "001-book-abc123.json", 100)
    record(tmp_path, out, "001", source_basename="001 - book.pdf",
           source_sha256=DIGEST, source_pages=100, outputs=[name])
    assert is_complete(tmp_path, out, "001", DIGEST, 100)


def test_record_refuses_truncated_conversion(tmp_path):
    """The 22-document defect: a merge ran, but the book was not read."""
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "009-binh-giai.json", 4)
    with pytest.raises(ManifestError, match="4/86"):
        record(tmp_path, out, "009", source_basename="009 - Binh giai.pdf",
               source_sha256=DIGEST, source_pages=86, outputs=[name])
    assert not is_complete(tmp_path, out, "009", DIGEST, 86)


def test_record_refuses_truncated_split_part(tmp_path):
    """The real 018: part1 kept 16 pages of its 132-page range."""
    out = tmp_path / "out"; out.mkdir()
    names = [write_output(out, "018-part1.json", 16),
             write_output(out, "018-part2.json", 132)]
    with pytest.raises(ManifestError, match="148/264"):
        record(tmp_path, out, "018", source_basename="018 - Dia loi.pdf",
               source_sha256=DIGEST, source_pages=264, outputs=names, parts=2)


def test_record_refuses_outputs_missing_on_disk(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    with pytest.raises(ManifestError, match="missing on disk"):
        record(tmp_path, out, "001", source_basename="001 - x.pdf",
               source_sha256=DIGEST, source_pages=10, outputs=["absent.json"])


def test_record_rejects_path_traversal_in_output_names(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    with pytest.raises(ManifestError, match="plain filenames"):
        record(tmp_path, out, "001", source_basename="001 - x.pdf",
               source_sha256=DIGEST, source_pages=10, outputs=["../escape.json"])


def test_record_requires_document_number(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    with pytest.raises(ManifestError):
        record(tmp_path, out, "", source_basename="x.pdf", source_sha256=DIGEST,
               source_pages=10, outputs=["x.json"])


def test_record_rejects_empty_outputs(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    with pytest.raises(ManifestError):
        record(tmp_path, out, "001", source_basename="x.pdf", source_sha256=DIGEST,
               source_pages=10, outputs=[])


# ---------------------------------------------------------- re-verification

def test_changed_source_digest_invalidates_completion(tmp_path):
    """A re-edited book must convert again even though its number is unchanged."""
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "001-book.json", 100)
    record(tmp_path, out, "001", source_basename="001 - book.pdf",
           source_sha256=DIGEST, source_pages=100, outputs=[name])
    assert not is_complete(tmp_path, out, "001", "b" * 64, 100)


def test_deleted_output_invalidates_completion(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "001-book.json", 100)
    record(tmp_path, out, "001", source_basename="001 - book.pdf",
           source_sha256=DIGEST, source_pages=100, outputs=[name])
    (out / name).unlink()
    assert not is_complete(tmp_path, out, "001", DIGEST, 100)


def test_output_truncated_after_recording_invalidates_completion(tmp_path):
    """Coverage is re-checked on read, not trusted from the recorded flag."""
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "001-book.json", 100)
    record(tmp_path, out, "001", source_basename="001 - book.pdf",
           source_sha256=DIGEST, source_pages=100, outputs=[name])
    write_output(out, name, 4)
    assert not is_complete(tmp_path, out, "001", DIGEST, 100)


def test_unknown_document_is_not_complete(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    assert not is_complete(tmp_path, out, "044", DIGEST, 100)


def test_blank_document_number_is_never_complete(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    assert not is_complete(tmp_path, out, "", DIGEST, 100)


# ---------------------------------------------------------------- splits

def test_split_document_tracked_as_one_unit(tmp_path):
    """Parts carry their own job_ids; the manifest records the book once."""
    out = tmp_path / "out"; out.mkdir()
    names = [write_output(out, "069-tv-chan-thuyen-part1-e8ff12cd22d4.json", 161),
             write_output(out, "069-tv-chan-thuyen-part2-1e69b0a29c33.json", 161)]
    record(tmp_path, out, "069", source_basename="069 - TV_chan_thuyen.pdf",
           source_sha256=DIGEST, source_pages=322, outputs=names, parts=2)
    assert is_complete(tmp_path, out, "069", DIGEST, 322)


def test_interrupted_split_is_not_complete(tmp_path):
    """The real 069: part 2 was killed mid-run, so half the book exists."""
    out = tmp_path / "out"; out.mkdir()
    name = write_output(out, "069-part1.json", 161)
    with pytest.raises(ManifestError, match="161/322"):
        record(tmp_path, out, "069", source_basename="069 - TV_chan_thuyen.pdf",
               source_sha256=DIGEST, source_pages=322, outputs=[name], parts=2)
    assert not is_complete(tmp_path, out, "069", DIGEST, 322)


# ---------------------------------------------------------------- adoption

def test_adopt_backfills_complete_pre_manifest_output(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    write_output(out, "028-luan-giai-ca6f8c9ac3fc.json", 201)
    (out / "028-luan-giai-ca6f8c9ac3fc.provenance.json").write_text("{}", encoding="utf-8")
    assert adopt_existing_outputs(tmp_path, out, "028",
                                  source_basename="028 - LUAN-GIAI.pdf",
                                  source_sha256=DIGEST, source_pages=201)
    entry = load(tmp_path)["documents"]["028"]
    assert entry["outputs"] == ["028-luan-giai-ca6f8c9ac3fc.json"], \
        "provenance sidecars are not conversion outputs"


def test_adopt_refuses_truncated_pre_manifest_output(tmp_path):
    """22 of the 62 pre-manifest documents are short and must not be adopted."""
    out = tmp_path / "out"; out.mkdir()
    write_output(out, "021-hoang-quy-son.json", 4)
    assert not adopt_existing_outputs(tmp_path, out, "021",
                                      source_basename="021 - Hoang Quy Son.pdf",
                                      source_sha256=DIGEST, source_pages=75)
    assert not is_complete(tmp_path, out, "021", DIGEST, 75)


def test_adopt_ignores_quality_sidecars(tmp_path):
    """The legacy library keeps .quality.json alongside content JSON."""
    out = tmp_path / "out"; out.mkdir()
    write_output(out, "672-tuong-luong.json", 50)
    (out / "672-tuong-luong.quality.json").write_text("{}", encoding="utf-8")
    adopt_existing_outputs(tmp_path, out, "672", source_basename="672 - x.pdf",
                           source_sha256=DIGEST, source_pages=50)
    assert load(tmp_path)["documents"]["672"]["outputs"] == ["672-tuong-luong.json"]


def test_adopt_returns_false_when_nothing_to_adopt(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    assert not adopt_existing_outputs(tmp_path, out, "044", source_basename="044 - x.pdf",
                                      source_sha256=DIGEST, source_pages=10)
    assert not (tmp_path / MANIFEST_NAME).exists()


def test_find_outputs_matches_only_this_document(tmp_path):
    write_output(tmp_path, "018-dia-loi.json", 10)
    write_output(tmp_path, "180-other.json", 10)
    assert find_outputs(tmp_path, "018") == ["018-dia-loi.json"]


# ---------------------------------------------------------------- integrity

def test_absent_manifest_reads_as_empty(tmp_path):
    assert load(tmp_path) == {"version": 2, "documents": {}}


def test_corrupt_manifest_raises_instead_of_silently_reconverting(tmp_path):
    """Returning empty here would re-convert the whole batch and burn quota."""
    (tmp_path / MANIFEST_NAME).write_text('{"version":2,"documents":{"001"', encoding="utf-8")
    with pytest.raises(ManifestError):
        load(tmp_path)


def test_rejects_manifest_with_wrong_version(tmp_path):
    (tmp_path / MANIFEST_NAME).write_text(json.dumps({"version": 99, "documents": {}}),
                                          encoding="utf-8")
    with pytest.raises(ManifestError):
        load(tmp_path)


def test_quarantine_lets_next_run_rebuild(tmp_path):
    (tmp_path / MANIFEST_NAME).write_text("garbage", encoding="utf-8")
    spoiled = quarantine(tmp_path)
    assert spoiled is not None and spoiled.exists()
    assert load(tmp_path) == {"version": 2, "documents": {}}


def test_quarantine_of_absent_manifest_is_harmless(tmp_path):
    assert quarantine(tmp_path) is None


def test_records_survive_each_other(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    for num in ("001", "002", "003"):
        name = write_output(out, f"{num}-x.json", 10)
        record(tmp_path, out, num, source_basename=f"{num} - x.pdf",
               source_sha256=DIGEST, source_pages=10, outputs=[name])
    assert sorted(load(tmp_path)["documents"]) == ["001", "002", "003"]


def test_writing_manifest_does_not_change_directory_mode(tmp_path):
    """The manifest may sit beside user libraries; it must not reshare them."""
    out = tmp_path / "out"; out.mkdir(mode=0o775)
    state = tmp_path / "state"; state.mkdir(mode=0o775)
    before = state.stat().st_mode
    name = write_output(out, "001-x.json", 10)
    record(state, out, "001", source_basename="001 - x.pdf", source_sha256=DIGEST,
           source_pages=10, outputs=[name])
    assert state.stat().st_mode == before
    assert out.stat().st_mode & 0o777 == 0o775


def test_coverage_floor_is_documented_value():
    assert COVERAGE_FLOOR == 0.95

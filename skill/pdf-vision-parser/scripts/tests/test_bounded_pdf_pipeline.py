"""Focused contracts for the bounded renderer, QA report, and atomic merge."""

import hashlib
import importlib.util
import json
import os
import sys
import time
from types import SimpleNamespace
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


renderer = _load("bounded_renderer_test", "step1.5_render_pages.py")
qa = _load("bounded_qa_test", "step2.75_qa_sweep.py")
merge = _load("bounded_merge_test", "step3_merge.py")
vision_runner = _load("bounded_vision_runner_test", "bounded_vision_runner.py")
safe_pipeline = _load("safe_pdf_pipeline_test", "safe_pdf_pipeline.py")
from lib import resource_evidence


def _safe_manifest(tmp_path: Path) -> tuple[Path, Path, dict]:
    md_dir = tmp_path / "md"
    png = tmp_path / "slice image.png"
    md_dir.mkdir()
    png.write_bytes(b"png")
    png_hash = hashlib.sha256(b"png").hexdigest()
    manifest = {
        "mode": "safe_pdf_metadata_only", "pdf_vision_only": True,
        "pages": [1], "source_basename": "fixture.pdf", "source_sha256": "source",
        "rendered_pages": [{"source_page": 1, "page_id": 0, "png_path": str(png), "png_sha256": png_hash}],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={png_hash} -->\n"
        "<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>Fixture text\n",
        encoding="utf-8",
    )
    return md_dir, manifest_path, manifest


def test_large_profile_reduces_200_to_150_dpi():
    metadata = {"source_bytes": 200_000_001, "page_count": 1,
                "pages": [{"width_points": 3600, "height_points": 3600}]}
    profile = renderer.choose_render_profile(metadata, pixel_budget=60_000_000)
    assert profile["dpi"] == 150
    assert profile["quality_warning"] == "reduced_to_150_dpi_for_pixel_budget"


def test_metadata_inspection_stops_before_an_unbounded_page_list(tmp_path: Path, monkeypatch):
    source = tmp_path / "many-pages.pdf"
    source.write_bytes(b"fixture")

    class FakeDocument:
        page_count = renderer.MAX_METADATA_PAGES + 1

        def __iter__(self):
            for _ in range(self.page_count):
                yield SimpleNamespace(rect=SimpleNamespace(width=72, height=72))

        def close(self):
            return None

    monkeypatch.setitem(sys.modules, "fitz", SimpleNamespace(open=lambda _path: FakeDocument()))
    with pytest.raises(renderer.RenderError, match="metadata"):
        renderer.inspect_pdf(source)


def test_safe_qa_and_merge_remove_vision_source(tmp_path: Path):
    md_dir, manifest_path, manifest = _safe_manifest(tmp_path)
    report_path = tmp_path / "qa.json"
    report = qa.run_qa(md_dir, manifest_path, report_path=report_path)
    assert report["overall_status"] == "PASS"
    assert report_path.exists()

    temporary = tmp_path / "artifact.part"
    metadata = merge.merge_to_temp(md_dir, temporary, manifest, None)
    merge.validate_json_stream(temporary, metadata, [0])
    document = json.loads(temporary.read_text(encoding="utf-8"))
    assert document["metadata"]["total_pages"] == 1
    assert "VISION_SOURCE" not in document["top_level"]["full_markdown"]
    assert document["split_level"][0]["page_number"] == 0


def test_duplicate_anchor_id_is_rejected_by_qa_and_merge(tmp_path: Path):
    md_dir, manifest_path, manifest = _safe_manifest(tmp_path)
    png = manifest["rendered_pages"][0]["png_path"]
    digest = manifest["rendered_pages"][0]["png_sha256"]
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={digest} -->\n"
        "<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>first\n"
        "<a id='0-1' box='[0.2, 0.2, 0.8, 0.3]'></a>second\n",
        encoding="utf-8",
    )
    report = qa.run_qa(md_dir, manifest_path)
    assert report["overall_status"] == "HARD_FAIL"
    with pytest.raises(ValueError, match="duplicate grounding ID"):
        merge.merge_to_temp(md_dir, tmp_path / "artifact.part", manifest, None)


@pytest.mark.parametrize(
    "artifact, pattern",
    [
        (
            b'{"metadata":{"source":"fixture.pdf","schema_version":"ade_landing_ai_v1",'
            b'"total_pages":1,"total_chunks":2,"grounded_elements":2},'
            b'"top_level":{"full_markdown":""},"split_level":[{"page_number":0,"markdown":""}],'
            b'"chunk_level":[{"chunk_id":"0-0","page_number":0,"type":"chunkText","content":"x"},'
            b'{"chunk_id":"0-0","page_number":0,"type":"chunkText","content":"y"}],'
            b'"grounding":{"0-0":{},"0-1":{}},"grounding_map":{"0-0":{},"0-1":{}}}',
            "chunk IDs",
        ),
        (
            b'{"metadata":{"source":"fixture.pdf","schema_version":"ade_landing_ai_v1",'
            b'"total_pages":1,"total_chunks":1,"grounded_elements":2},'
            b'"top_level":{"full_markdown":""},"split_level":[{"page_number":0,"markdown":""}],'
            b'"chunk_level":[{"chunk_id":"0-0","page_number":0,"type":"chunkText","content":"x"}],'
            b'"grounding":{"0-0":{},"0-1":{}},"grounding_map":{"0-0":{},"0-0":{}}}',
            "duplicated",
        ),
        (
            b'{"metadata":{"source":"fixture.pdf","schema_version":"ade_landing_ai_v1",'
            b'"total_pages":1,"total_chunks":1,"grounded_elements":1},'
            b'"top_level":{"full_markdown":""},"split_level":[{"page_number":0,"markdown":""}],'
            b'"chunk_level":[{"chunk_id":"evil","page_number":0,"type":"chunkText","content":"x"}],'
            b'"grounding":{"evil":{}},"grounding_map":{"evil":{}}}',
            "invalid page prefix",
        ),
        (
            b'{"metadata":{"source":"fixture.pdf","schema_version":"ade_landing_ai_v1",'
            b'"total_pages":1,"total_chunks":1,"grounded_elements":1},'
            b'"top_level":{"full_markdown":""},"split_level":[{"page_number":0,"markdown":""}],'
            b'"chunk_level":[{"chunk_id":"0-0","page_number":0,"type":"chunkText","content":"x"}],'
            b'"grounding":{"0-1":{}},"grounding_map":{"0-1":{}}}',
            "missing from grounding",
        ),
        (
            b'{"metadata":{"source":"fixture.pdf","schema_version":"ade_landing_ai_v1",'
            b'"total_pages":1,"total_chunks":1,"grounded_elements":1},'
            b'"top_level":{"full_markdown":""},"split_level":[{"page_number":0,"markdown":""}],'
            b'"chunk_level":[{"chunk_id":"0-01","page_number":0,"type":"chunkText","content":"x"}],'
            b'"grounding":{"0-01":{}},"grounding_map":{"0-01":{}}}',
            "invalid page prefix or format",
        ),
    ],
)
def test_stream_validator_rejects_duplicate_chunk_or_map_keys(
    tmp_path: Path, artifact: bytes, pattern: str
):
    path = tmp_path / "artifact.json"
    path.write_bytes(artifact)
    with pytest.raises(ValueError, match=pattern):
        merge.validate_json_stream(
            path,
            {"schema_version": "ade_landing_ai_v1", "total_pages": 1},
            [0],
        )


def test_merge_rejects_mismatched_json_delimiters(tmp_path: Path):
    artifact = tmp_path / "invalid.json"
    artifact.write_bytes(
        b'{"schema_version":"ade_landing_ai_v1","total_pages":1,"total_chunks":0,'
        b'"page_number":0]'
    )
    with pytest.raises(ValueError, match="closing delimiter|container"):
        merge._validate_json_syntax(artifact)


def test_merge_reuses_one_stable_part_path_and_records_qa_policy(tmp_path: Path, monkeypatch):
    md_dir, manifest_path, manifest = _safe_manifest(tmp_path)
    manifest.update({
        "pipeline_version": 4, "model_set": ["model"], "render_dpi": 300,
        "slice_size": 1, "soft_qa_policy": "reject", "policy_fingerprint": "policy",
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    stale_part = output_dir / ".fixture.json.part"
    stale_part.write_bytes(b"stale")
    monkeypatch.setattr(sys, "argv", ["step3_merge.py", "--name", "fixture",
                                      "--md-dir", str(md_dir), "--manifest", str(manifest_path),
                                      "--output-dir", str(output_dir)])
    assert merge.main() == 0
    assert not stale_part.exists()
    provenance = json.loads((output_dir / "fixture.provenance.json").read_text(encoding="utf-8"))
    assert provenance["soft_qa_policy"] == "reject"


def test_merge_rejects_an_oversized_page_set(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    for page_id in range(merge.MAX_METADATA_PAGES + 1):
        (md_dir / f"page_{page_id}.md").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="page set"):
        merge._page_files(md_dir, {})


def test_merge_rejects_aggregate_page_bytes_before_processing(tmp_path: Path, monkeypatch):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    monkeypatch.setattr(merge, "MERGE_INPUT_BYTES", 3)
    (md_dir / "page_0.md").write_text("xx", encoding="utf-8")
    (md_dir / "page_1.md").write_text("xx", encoding="utf-8")
    with pytest.raises(ValueError, match="merge input cap"):
        merge._page_files(md_dir, {})


def test_qa_stops_before_listing_unbounded_slice_files(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    for index in range(qa.MAX_SLICE_FILES + 1):
        (md_dir / f"page_{index}.md").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="slice markdown"):
        qa.run_qa(md_dir, manifest_path=None)


def test_safe_qa_rejects_force_accept_and_alias(tmp_path: Path):
    md_dir, manifest_path, _ = _safe_manifest(tmp_path)
    (md_dir / "page_00.md").write_text("alias", encoding="utf-8")
    (md_dir / "page_0.md").write_text("<!-- QA_WARNING: legacy -->", encoding="utf-8")
    report = qa.run_qa(md_dir, manifest_path)
    assert report["overall_status"] == "HARD_FAIL"
    assert report["hard_issue_count"] >= 2


def test_safe_qa_does_not_continue_without_an_explicit_manifest(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="not an object"):
        qa.run_qa(md_dir, manifest)


def test_vision_runner_stops_output_growth(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    log_file = tmp_path / "agy.log"
    log_file.touch()
    command = [sys.executable, "-c",
               "from pathlib import Path; Path(r'%s').write_bytes(b'x' * 2048)" % (md_dir / "page_0.md")]
    try:
        vision_runner.run(command, md_dir, log_file, max_files=4, max_md_bytes=1024,
                          max_page_bytes=1024, max_log_bytes=1024)
    except vision_runner.OutputLimitError:
        pass
    else:
        raise AssertionError("watchdog accepted output beyond its byte cap")


def test_vision_runner_kills_child_when_watchdog_scan_hits_filesystem_race(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    log_file = tmp_path / "agy.log"
    log_file.touch()
    pid_file = tmp_path / "child.pid"
    command = [sys.executable, "-c", (
        "import os,time; from pathlib import Path; "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        f"Path({str(log_file)!r}).unlink(); time.sleep(30)"
    )]
    with pytest.raises(FileNotFoundError):
        vision_runner.run(command, md_dir, log_file, max_files=4, max_md_bytes=1024,
                          max_page_bytes=1024, max_log_bytes=1024)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if pid_file.exists():
            pid = int(pid_file.read_text())
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
        time.sleep(0.05)
    else:
        raise AssertionError("watchdog left the agy child alive after a filesystem race")


@pytest.mark.parametrize("detached_code", [
    (
        "import os,time; from pathlib import Path; child=os.fork(); "
        "time.sleep(0.2) if child else "
        f"(Path({str(Path('PID_FILE'))!r}).write_text(str(os.getpid())), time.sleep(30))"
    ),
    (
        "import os,time; from pathlib import Path; child=os.fork(); "
        "time.sleep(0.2) if child else "
        f"(os.setsid(), (lambda grandchild: os._exit(0) if grandchild else "
        f"(Path({str(Path('PID_FILE'))!r}).write_text(str(os.getpid())), time.sleep(30)))(os.fork()))"
    ),
])
def test_vision_runner_rejects_and_reaps_detached_descendants(
    tmp_path: Path, detached_code: str
):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    log_file = tmp_path / "agy.log"
    log_file.touch()
    pid_file = tmp_path / "descendant.pid"
    command_code = detached_code.replace("PID_FILE", str(pid_file))
    with pytest.raises(vision_runner.OutputLimitError, match="descendant"):
        vision_runner.run(
            [sys.executable, "-c", command_code],
            md_dir,
            log_file,
            max_files=4,
            max_md_bytes=1024,
            max_page_bytes=1024,
            max_log_bytes=1024,
        )
    assert pid_file.exists()
    descendant_pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(descendant_pid, 0)


def test_slice_prompt_template_is_read_with_a_hard_byte_bound(tmp_path: Path, monkeypatch):
    (tmp_path / "ade_prompt_vision.txt").write_bytes(
        b"x" * (safe_pipeline.CONTEXT_PROMPT_BYTES + 1)
    )
    monkeypatch.setattr(safe_pipeline, "SCRIPT_DIR", tmp_path)
    with pytest.raises(safe_pipeline.PipelineError, match="context ceiling"):
        safe_pipeline._load_template("slice-00001-00001", 1, 1, tmp_path, tmp_path,
                                     tmp_path / "render_manifest.json")


def test_vision_runner_rejects_output_directories(tmp_path: Path):
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    (md_dir / "nested").mkdir()
    log_file = tmp_path / "agy.log"
    log_file.touch()
    with pytest.raises(vision_runner.OutputLimitError, match="directory"):
        vision_runner.inspect_outputs(md_dir, log_file, max_files=64, max_md_bytes=1024,
                                      max_page_bytes=1024, max_log_bytes=1024)


def test_file_worker_context_rejects_direct_execution(monkeypatch):
    monkeypatch.delenv("PDF_PARENT_UNIT", raising=False)
    with pytest.raises(safe_pipeline.PipelineError, match="parent-unit"):
        safe_pipeline._require_file_worker_context("owner", "a" * 24)


def test_metadata_manifest_rejects_unbounded_render_policy():
    manifest = {
        "pdf_vision_only": True,
        "source_sha256": "source",
        "page_count": 1,
        "page_mapping": [{"source_page": 1, "page_id": 0,
                           "width_points": 72, "height_points": 72}],
        "render_profile": {"pixel_budget": 10**12, "slice_pixel_budget": 10**12,
                            "dpi": 300, "slice_size": 4},
    }
    with pytest.raises(safe_pipeline.PipelineError, match="frozen safety policy"):
        safe_pipeline._validate_metadata_manifest(manifest, "source")


def test_slice_manifest_points_to_the_active_render_manifest(tmp_path: Path):
    slice_dir = tmp_path / "slice-00001-00001"
    rendered = {"rendered_pages": [{"page_id": 0, "png_path": "/tmp/0001.png"}]}
    manifest = safe_pipeline._manifest_for_slice({}, "slice-00001-00001", 1, 1, rendered, slice_dir)
    assert Path(manifest["render_manifest"]) == slice_dir / "png" / "render_manifest.json"


def test_safe_qa_rejects_same_name_from_another_render_path(tmp_path: Path):
    md_dir, manifest_path, manifest = _safe_manifest(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    wrong_path = other / Path(manifest["rendered_pages"][0]["png_path"]).name
    wrong_path.write_bytes(b"png")
    png_hash = manifest["rendered_pages"][0]["png_sha256"]
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {wrong_path} sha256={png_hash} -->\n"
        "<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>Fixture text\n",
        encoding="utf-8",
    )
    report = qa.run_qa(md_dir, manifest_path)
    assert report["overall_status"] == "HARD_FAIL"


def test_resume_requires_matching_page_hash_and_exact_binding(tmp_path: Path):
    state_dir = tmp_path / "state" / "jobs" / ("a" * 24)
    canonical = state_dir / "pages"
    canonical.mkdir(parents=True)
    png_path = (tmp_path / "render" / "0001.png").resolve()
    png_hash = "a" * 64
    page = canonical / "page_0.md"
    page.write_text(
        f"<!-- VISION_SOURCE: {png_path} sha256={png_hash} -->\n"
        "<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>ok\n",
        encoding="utf-8",
    )
    record = {"status": "complete", "binding": {"page_id": 0, "png_path": str(png_path),
                                                   "png_sha256": png_hash},
              "markdown_sha256": safe_pipeline._sha256(page)}
    (state_dir / "resume.json").write_text(json.dumps({
        "version": 2, "source_sha256": "source", "page_count": 1,
        "policy_fingerprint": "policy", "pages": {"0": record},
    }), encoding="utf-8")
    loaded = safe_pipeline._load_resume(state_dir, canonical, "source", 1, "policy")
    assert "0" in loaded["pages"]

    page.write_text(page.read_text(encoding="utf-8") + "changed", encoding="utf-8")
    loaded = safe_pipeline._load_resume(state_dir, canonical, "source", 1, "policy")
    assert loaded["pages"] == {}
    assert not page.exists()


def test_resume_rejects_an_oversized_page_ledger(tmp_path: Path):
    state_dir = tmp_path / "state"
    canonical = state_dir / "pages"
    canonical.mkdir(parents=True)
    entries = {str(index): {} for index in range(safe_pipeline.MAX_METADATA_PAGES + 1)}
    (state_dir / "resume.json").write_text(json.dumps({
        "version": 2, "source_sha256": "source", "page_count": 1,
        "policy_fingerprint": "policy", "pages": entries,
    }), encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="resume page ledger"):
        safe_pipeline._load_resume(state_dir, canonical, "source", 1, "policy")


def test_durable_file_session_budget_stops_fourth_slice_launch(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    safe_pipeline._load_file_deadline(state_dir, "source")
    slice_id = "slice-00001-00001"
    assert [safe_pipeline._reserve_file_launch(state_dir, "source", slice_id) for _ in range(3)] == [1, 2, 3]
    assert safe_pipeline._load_file_deadline(state_dir, "source") > 0
    with pytest.raises(safe_pipeline.PipelineError, match=slice_id):
        safe_pipeline._reserve_file_launch(state_dir, "source", slice_id)


def test_file_session_ledger_rejects_unbounded_slice_keys(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "runtime-budget.json").write_text(json.dumps({
        "version": 1, "source_sha256": "source", "started_at": 1,
        "limit_seconds": safe_pipeline.FILE_RUNTIME_SECONDS,
        "launches_used": 0,
        "slice_launches": {f"slice-{index:04d}": 1
                            for index in range(safe_pipeline.MAX_METADATA_PAGES + 1)},
    }), encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="counters"):
        safe_pipeline._load_file_deadline(state_dir, "source")


@pytest.mark.parametrize("started_at", [float("nan"), float("inf"), float("-inf")])
def test_file_session_ledger_rejects_non_finite_start_time(tmp_path: Path, started_at: float):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "runtime-budget.json").write_text(json.dumps({
        "version": 1, "source_sha256": "source", "started_at": started_at,
        "limit_seconds": safe_pipeline.FILE_RUNTIME_SECONDS,
        "launches_used": 0, "slice_launches": {},
    }), encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="start time"):
        safe_pipeline._load_file_deadline(state_dir, "source")


def test_file_session_ledger_rejects_coerced_counters_before_launch(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "runtime-budget.json").write_text(json.dumps({
        "version": 1, "source_sha256": "source", "started_at": time.time(),
        "limit_seconds": safe_pipeline.FILE_RUNTIME_SECONDS,
        "launches_used": "0", "slice_launches": {},
    }), encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="session-launch ledger"):
        safe_pipeline._reserve_file_launch(state_dir, "source", "slice-00001-00001")


def test_file_session_ledger_rejects_future_start_time(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "runtime-budget.json").write_text(json.dumps({
        "version": 1, "source_sha256": "source", "started_at": time.time() + 1_000_000,
        "limit_seconds": safe_pipeline.FILE_RUNTIME_SECONDS,
        "launches_used": 0, "slice_launches": {},
    }), encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="wall-clock"):
        safe_pipeline._load_file_deadline(state_dir, "source")


def test_attempt_history_corruption_fails_closed(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "attempt-history.json").write_text("[]", encoding="utf-8")
    with pytest.raises(safe_pipeline.PipelineError, match="JSON contract|attempt history"):
        safe_pipeline._record_attempt(state_dir, "slice-1", 1, error="failed")


def test_batch_session_budget_is_owner_bound_and_atomic(tmp_path: Path):
    budget = tmp_path / "session-budget.json"
    started_at = time.time() - 60
    budget.write_text(json.dumps({"version": 3, "owner": "owner", "status": "running",
                                  "batch_key": "a" * 64, "limit": 10_000,
                                  "used": 0, "remaining": 10_000,
                                  "started_at": started_at,
                                  "deadline": started_at + safe_pipeline.BATCH_RUNTIME_SECONDS}), encoding="utf-8")
    safe_pipeline._reserve_batch_launch(budget, "owner")
    assert json.loads(budget.read_text(encoding="utf-8"))["used"] == 1
    with pytest.raises(safe_pipeline.PipelineError, match="identity"):
        safe_pipeline._reserve_batch_launch(budget, "other")


def test_resource_evidence_keeps_only_bounded_metric_history(tmp_path: Path):
    path = tmp_path / "resource-evidence.json"
    for value in range(8):
        resource_evidence.record(path, "vision", {
            "cgroup_empty": True,
            "metrics_sampled": True,
            "metrics": {"memory_peak": value, "memory_max": value + 100,
                         "swap_max": 0, "swap_current": 0},
        })
    evidence = json.loads(path.read_text(encoding="utf-8"))
    record = evidence["stages"]["vision"]
    assert record["runs"] == 8
    assert record["memory_max_values"] == [104, 105, 106, 107]
    assert len(record["swap_max_values"]) == 1


def test_resource_evidence_rejects_malformed_existing_state(tmp_path: Path):
    path = tmp_path / "resource-evidence.json"
    path.write_text(json.dumps({"version": 1, "stages": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="stages"):
        resource_evidence.record(path, "vision", {})


def test_resource_evidence_does_not_accept_nonzero_swap_cap(tmp_path: Path):
    path = tmp_path / "resource-evidence.json"
    evidence = {
        "version": 1,
        "stages": {
            stage: {"runs": 1, "cgroup_empty": True, "metrics_sampled": True,
                    "memory_peak_max": 1, "memory_max_values": [2],
                    "swap_max_values": [1], "swap_current_max": 0,
                    "oom_events": 0, "oom_kill_events": 0}
            for stage in resource_evidence.REQUIRED_STAGES
        },
    }
    assert not resource_evidence.is_complete(evidence)


def test_safe_worker_classifies_unexpected_exception(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(safe_pipeline, "_require_file_worker_context", lambda *_args: None)
    def raise_unexpected(*_args, **_kwargs):
        raise NameError("regression")

    monkeypatch.setattr(safe_pipeline, "run_file", raise_unexpected)
    result = safe_pipeline.main([
        "--source", str(tmp_path / "source.pdf"), "--state-dir", str(state_dir),
        "--output-dir", str(tmp_path / "output"), "--owner", "owner",
        "--job-id", "a" * 24, "--output-name", "output", "--source-basename", "source.pdf",
        "--batch-budget-file", str(tmp_path / "budget.json"),
    ])
    assert result == 1
    failure = json.loads((state_dir / "failure.json").read_text(encoding="utf-8"))
    assert failure["classification"] == "safety"
    assert "regression" in failure["reason"]

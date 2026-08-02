from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from batch_supervisor import (BatchSupervisor, Job, SafetyError, _record_completion,
                              _dry_run_plan, _open_batch_budget,
                              _reconcile_stale_jobs, _require_private_runtime,
                              _valid_output_pair, _write_json, enumerate_pdfs,
                              make_job, prune_state, resolve_roots)
from lib.job_identity import IdentityError


class FakeResource:
    def __init__(self, mutate: bool = False):
        self.calls: list[tuple[str, list[str]]] = []
        self.mutate = mutate

    def preflight_resource_backend(self):
        return {"safe": True}

    def preflight_vision_sandbox(self):
        return {"safe": True}

    def sweep_orphaned_units(self, **_kwargs):
        return []

    def run_in_service(self, *, command, unit, **_kwargs):
        self.calls.append((unit, command))
        if self.mutate:
            Path(command[-1]).write_bytes(b"changed")
        return {"success": True, "cgroup_empty": True, "unit": unit}

    def stop_unit(self, _unit):
        return None


class BatchSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.state = self.root / "state"
        self.output = self.root / "output"
        self.runtime.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def pdf(self, name: str, content: bytes = b"pdf") -> Path:
        path = self.root / name
        path.write_bytes(content)
        return path

    def test_queue_uses_raw_filename_byte_order_and_is_a_snapshot(self):
        self.pdf("z.pdf")
        self.pdf("a.pdf")
        self.pdf("á.pdf")
        queue = enumerate_pdfs(self.root)
        self.pdf("later.pdf")
        self.assertEqual([path.name for path in queue], [
            path.name for path in sorted(queue, key=lambda item: os.fsencode(item.name))
        ])
        self.assertNotIn("later.pdf", [path.name for path in queue])

    def test_queue_rejects_more_files_than_the_batch_launch_budget(self):
        for index in range(4):
            self.pdf(f"queue-{index}.pdf")
        with patch("batch_supervisor.SESSION_LAUNCHES_PER_BATCH", 3):
            with self.assertRaisesRegex(SafetyError, "batch limit"):
                enumerate_pdfs(self.root)

    def test_state_and_output_roots_may_not_overlap(self):
        shared = self.root / "shared"
        with patch.dict(os.environ, {"PDF_STATE_ROOT": str(shared),
                                     "PDF_OUTPUT_DIR": str(shared / "output")}):
            with self.assertRaisesRegex(SafetyError, "must not overlap"):
                resolve_roots(self.root)

    def test_dry_run_persists_a_plan_without_snapshot_or_output(self):
        import fitz

        source = self.root / "dry-run.pdf"
        document = fitz.open()
        document.new_page(width=72, height=72)
        document.save(source)
        document.close()
        self.state.mkdir()
        result = _dry_run_plan(
            self.runtime, self.state, [source], FakeResource(),
            SimpleNamespace(memory_max=1024), 2048, fail_fast=False,
        )
        self.assertEqual(result, 0)
        plan = json.loads((self.state / "dry-run-plan.json").read_text(encoding="utf-8"))
        self.assertFalse(plan["executes_conversion"])
        self.assertEqual(plan["files"][0]["status"], "ready")
        self.assertFalse((self.state / "jobs").exists())
        self.assertFalse(self.output.exists())

    def test_sequential_worker_calls_and_checkpoints(self):
        first, second = self.pdf("b.pdf"), self.pdf("a.pdf")
        first_job, second_job = make_job(first), make_job(second)
        resource = FakeResource()
        result = BatchSupervisor(self.runtime, self.state, self.output, resource, worker_limits="test").run(
            enumerate_pdfs(self.root), ["safe-worker"], False)
        self.assertEqual(result, 0)
        self.assertEqual([Path(call[1][-1]).parent.name for call in resource.calls],
                         [second_job.job_id, first_job.job_id])
        for path in (first, second):
            job = make_job(path)
            checkpoint = self.state / "jobs" / job.job_id / "checkpoint.json"
            self.assertEqual(json.loads(checkpoint.read_text())["status"], "complete")
        self.assertFalse((self.state / "active-batch.json").exists())

    def test_batch_session_budget_survives_owner_restart(self):
        source = self.pdf("one.pdf")
        first_path, first_deadline, _ = _open_batch_budget(self.state, "owner-a", [source])
        budget = json.loads(first_path.read_text())
        budget["used"] = 1
        budget["remaining"] -= 1
        first_path.write_text(json.dumps(budget), encoding="utf-8")
        second_path, second_deadline, _ = _open_batch_budget(self.state, "owner-b", [source])
        resumed = json.loads(second_path.read_text())
        self.assertEqual(second_path, first_path)
        self.assertEqual(resumed["used"], 1)
        self.assertEqual(resumed["owner"], "owner-b")
        self.assertEqual(second_deadline, first_deadline)

    def test_expired_batch_session_budget_fails_closed(self):
        source = self.pdf("one.pdf")
        path, _, _ = _open_batch_budget(self.state, "owner", [source])
        budget = json.loads(path.read_text())
        budget["deadline"] = 1
        path.write_text(json.dumps(budget), encoding="utf-8")
        with self.assertRaisesRegex(SafetyError, "active-batch|wall-clock"):
            _open_batch_budget(self.state, "owner-2", [source])

    def test_future_batch_session_start_fails_closed(self):
        source = self.pdf("one.pdf")
        path, _, _ = _open_batch_budget(self.state, "owner", [source])
        budget = json.loads(path.read_text())
        budget["started_at"] = time.time() + 1_000_000
        budget["deadline"] = budget["started_at"] + 72 * 60 * 60
        path.write_text(json.dumps(budget), encoding="utf-8")
        with self.assertRaisesRegex(SafetyError, "active-batch values"):
            _open_batch_budget(self.state, "owner-2", [source])

    def test_non_finite_batch_session_start_fails_closed(self):
        source = self.pdf("one.pdf")
        path, _, _ = _open_batch_budget(self.state, "owner", [source])
        budget = json.loads(path.read_text())
        budget["started_at"] = math.nan
        budget["deadline"] = math.nan
        path.write_text(json.dumps(budget), encoding="utf-8")
        with self.assertRaisesRegex(SafetyError, "active-batch values"):
            _open_batch_budget(self.state, "owner-2", [source])

    def test_folder_restart_uses_pinned_queue_after_touch_and_added_file(self):
        source = self.pdf("one.pdf")
        path, deadline, jobs = _open_batch_budget(
            self.state, "owner-a", [source],
            invocation_mode="folder", invocation_target=self.root,
        )
        budget = json.loads(path.read_text())
        budget["used"] = 7
        budget["remaining"] -= 7
        path.write_text(json.dumps(budget), encoding="utf-8")
        source.touch()
        self.pdf("added.pdf")

        resumed_path, resumed_deadline, resumed_jobs = _open_batch_budget(
            self.state, "owner-b", None,
            invocation_mode="folder", invocation_target=self.root,
        )

        resumed = json.loads(resumed_path.read_text())
        self.assertEqual(resumed_path, path)
        self.assertEqual(resumed_deadline, deadline)
        self.assertEqual(resumed["used"], 7)
        self.assertEqual(resumed_jobs, jobs)
        self.assertEqual([job.source.name for job in resumed_jobs], ["one.pdf"])

    def test_folder_restart_rejects_changed_pinned_content(self):
        source = self.pdf("one.pdf")
        _open_batch_budget(
            self.state, "owner-a", [source],
            invocation_mode="folder", invocation_target=self.root,
        )
        source.write_bytes(b"different")
        with self.assertRaisesRegex(SafetyError, "pinned batch source"):
            _open_batch_budget(
                self.state, "owner-b", None,
                invocation_mode="folder", invocation_target=self.root,
            )

    def test_atomic_json_failure_removes_temporary_file(self):
        self.state.mkdir()
        target = self.state / "ledger.json"
        with patch("batch_supervisor.json.dump", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                _write_json(target, {"value": 1})
        self.assertFalse(list(self.state.glob(".ledger.json.*.tmp")))

    def test_prune_removes_legacy_batch_ledgers_at_capacity(self):
        source = self.pdf("one.pdf")
        legacy = self.state / "batches"
        legacy.mkdir(parents=True)
        for index in range(256):
            ledger = legacy / f"{index:064x}.json"
            ledger.write_text("{}", encoding="utf-8")
            (legacy / f".{ledger.name}.lock").write_text("", encoding="utf-8")
        (legacy / f".{'0' * 64}.json.{'f' * 32}.tmp").write_text(
            "partial", encoding="utf-8"
        )

        report = prune_state(
            self.runtime, self.state, older_than=0, max_bytes=0,
            dry_run=False, confirmed=True,
        )

        self.assertEqual(report["selected_batch_entries"], 513)
        self.assertFalse(legacy.exists())
        _, _, jobs = _open_batch_budget(self.state, "owner", [source])
        self.assertEqual([job.source for job in jobs], [source.resolve()])

    def test_prune_streams_legacy_ledgers_beyond_the_scan_bound(self):
        legacy = self.state / "batches"
        legacy.mkdir(parents=True)
        for index in range(1025):
            (legacy / f"{index:064x}.json").write_text("{}", encoding="utf-8")

        report = prune_state(
            self.runtime, self.state, older_than=0, max_bytes=0,
            dry_run=False, confirmed=True,
        )

        self.assertEqual(report["selected_batch_entries"], 1025)
        self.assertFalse(legacy.exists())

    def test_lock_contention_rejects_second_supervisor(self):
        source = self.pdf("one.pdf")
        lock_dir = self.runtime / "pdf-convert" / "locks"
        lock_dir.mkdir(parents=True)
        with (lock_dir / "supervisor.lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(SafetyError, "already owns"):
                BatchSupervisor(self.runtime, self.state, self.output, FakeResource(), worker_limits="test").run(
                    [source], ["safe-worker"], False)

    def test_alternate_runtime_root_cannot_create_a_second_user_lock(self):
        with self.assertRaisesRegex(SafetyError, "canonical systemd"):
            _require_private_runtime(str(self.runtime))

    def test_worker_receives_private_snapshot_not_mutable_source(self):
        source = self.pdf("one.pdf")
        original_job = make_job(source)
        resource = FakeResource(mutate=True)
        result = BatchSupervisor(self.runtime, self.state, self.output, resource, worker_limits="test").run(
            [source], ["safe-worker"], False)
        self.assertEqual(result, 0)
        checkpoint = self.state / "jobs" / original_job.job_id / "checkpoint.json"
        self.assertEqual(json.loads(checkpoint.read_text())["status"], "complete")
        self.assertEqual(source.read_bytes(), b"pdf")

    def test_source_identity_change_is_detected_before_snapshot(self):
        source = self.pdf("one.pdf")
        job = make_job(source)
        source.write_bytes(b"changed")
        supervisor = BatchSupervisor(self.runtime, self.state, self.output, FakeResource(), worker_limits="test")
        self.assertFalse(supervisor._source_unchanged(job))

    def test_missing_worker_fails_closed_before_any_worker_call(self):
        source = self.pdf("one.pdf")
        resource = FakeResource()
        with self.assertRaisesRegex(SafetyError, "worker"):
            BatchSupervisor(self.runtime, self.state, self.output, resource, worker_limits="test").run([source], None, False)
        self.assertEqual(resource.calls, [])

    def test_snapshot_identity_failure_makes_batch_fail(self):
        source = self.pdf("one.pdf")
        resource = FakeResource()
        with patch("batch_supervisor.create_source_snapshot", side_effect=IdentityError("changed")):
            result = BatchSupervisor(self.runtime, self.state, self.output, resource,
                                     worker_limits="test").run([source], ["safe-worker"], False)
        self.assertEqual(result, 1)
        self.assertEqual(resource.calls, [])

    def test_valid_output_skip_removes_bulk_job_state(self):
        source = self.pdf("one.pdf")
        job = make_job(source)
        job_dir = self.state / "jobs" / job.job_id
        job_dir.mkdir(parents=True)
        (job_dir / "source.pdf").write_bytes(b"stale snapshot")
        pages = job_dir / "pages"
        pages.mkdir()
        (pages / "page_0.md").write_bytes(b"stale page")
        output_name = f"one-{job.job_id[:12]}"
        artifact = self.output / f"{output_name}.json"
        provenance = self.output / f"{output_name}.provenance.json"
        self.output.mkdir()
        artifact_bytes = (b'{"metadata":{"source":"one.pdf","schema_version":"ade_landing_ai_v1",'
                          b'"total_pages":1,"total_chunks":0,"grounded_elements":0},'
                          b'"top_level":{"full_markdown":""},'
                          b'"split_level":[{"page_number":0,"markdown":""}],'
                          b'"chunk_level":[],"grounding":{},"grounding_map":{}}')
        artifact.write_bytes(artifact_bytes)
        provenance.write_text(json.dumps({
            "output_sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "page_count": 1,
            "schema_version": "ade_landing_ai_v1",
            "pipeline_version": 4,
            "policy_fingerprint": "policy",
            "soft_qa_policy": "reject",
            "model_set": ["gemini-3.1-pro-high"],
            "source_sha256": job.digest,
            "resource_evidence": {"version": 1, "stages": {
                stage: {"runs": 1, "cgroup_empty": True, "metrics_sampled": True,
                        "memory_peak_max": 1, "memory_max_values": [2],
                        "swap_max_values": [0], "swap_current_max": 0,
                        "oom_events": 0, "oom_kill_events": 0}
                for stage in ("prepare", "render", "vision", "qa", "merge")
            }},
        }), encoding="utf-8")
        resource = FakeResource()
        result = BatchSupervisor(self.runtime, self.state, self.output, resource,
                                 worker_limits="test").run([source], ["safe-worker"], False)
        self.assertEqual(result, 0)
        self.assertEqual(resource.calls, [])
        self.assertFalse(job_dir.exists())
        ledger = json.loads((self.state / "completion-ledger.json").read_text(encoding="utf-8"))
        self.assertEqual([entry["job_id"] for entry in ledger["entries"]], [job.job_id])
        sidecar = json.loads(provenance.read_text(encoding="utf-8"))
        sidecar["soft_qa_policy"] = "allow-with-warning"
        provenance.write_text(json.dumps(sidecar), encoding="utf-8")
        self.assertFalse(_valid_output_pair(artifact, provenance, source_sha256=job.digest,
                                            expected_models=["gemini-3.1-pro-high"]))
        sidecar["soft_qa_policy"] = "reject"
        invalid_shapes = [
            (b'{"metadata":{},"schema_version":"ade_landing_ai_v1","total_pages":1,'
             b'"page_number":0,"top_level":{"full_markdown":""},"split_level":[],'
             b'"chunk_level":[],"grounding":{},"grounding_map":{}}'),
            (b'{"metadata":{"source":"one.pdf","schema_version":"ade_landing_ai_v1",'
             b'"total_pages":1,"total_chunks":0,"grounded_elements":0},'
             b'"metadata":{"source":"one.pdf","schema_version":"ade_landing_ai_v1",'
             b'"total_pages":1,"total_chunks":0,"grounded_elements":0},'
             b'"top_level":{"full_markdown":""},"split_level":[],'
             b'"chunk_level":[],"grounding":{},"grounding_map":{}}'),
        ]
        for invalid in invalid_shapes:
            artifact.write_bytes(invalid)
            sidecar["output_sha256"] = hashlib.sha256(invalid).hexdigest()
            provenance.write_text(json.dumps(sidecar), encoding="utf-8")
            self.assertFalse(_valid_output_pair(
                artifact, provenance, source_sha256=job.digest,
                expected_models=["gemini-3.1-pro-high"],
            ))
        malformed = b'{"schema_version":"ade_landing_ai_v1","total_pages":1,"page_number":0]'
        artifact.write_bytes(malformed)
        sidecar["output_sha256"] = hashlib.sha256(malformed).hexdigest()
        provenance.write_text(json.dumps(sidecar), encoding="utf-8")
        self.assertFalse(_valid_output_pair(artifact, provenance, source_sha256=job.digest,
                                            expected_models=["gemini-3.1-pro-high"]))

    def test_prune_is_dry_run_by_default_and_deletes_only_confirmed_job(self):
        job = self.state / "jobs" / ("a" * 24)
        job.mkdir(parents=True)
        (job / "checkpoint.json").write_text('{"status":"failed"}', encoding="utf-8")
        (job / "payload.bin").write_bytes(b"x" * 32)
        report = prune_state(self.runtime, self.state, older_than=0, max_bytes=0,
                             dry_run=True, confirmed=False)
        self.assertEqual(report["selected_jobs"], 1)
        self.assertTrue(job.exists())
        prune_state(self.runtime, self.state, older_than=0, max_bytes=0,
                    dry_run=False, confirmed=True)
        self.assertFalse(job.exists())

    def test_reconcile_marks_abandoned_running_job_resumable(self):
        source = self.pdf("one.pdf")
        job = make_job(source)
        job_dir = self.state / "jobs" / job.job_id
        job_dir.mkdir(parents=True)
        (job_dir / "checkpoint.json").write_text(json.dumps({
            "version": 1, "status": "running", "job_id": job.job_id,
        }), encoding="utf-8")
        _reconcile_stale_jobs(self.state)
        checkpoint = json.loads((job_dir / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["status"], "aborted")

    def test_completion_ledger_is_capped_at_one_thousand_entries(self):
        self.state.mkdir()
        entries = [{"job_id": f"{index:024x}", "source_sha256": "a" * 64,
                    "output": f"/output/{index}.json", "skipped": False, "updated_at": index}
                   for index in range(1000)]
        (self.state / "completion-ledger.json").write_text(
            json.dumps({"version": 1, "entries": entries}), encoding="utf-8")
        job = Job(self.root / "new.pdf", 1, 1, "b" * 64, "f" * 24)
        _record_completion(self.state, job, self.output / "new.json", skipped=False)
        ledger = json.loads((self.state / "completion-ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["entries"]), 1000)
        self.assertEqual(ledger["entries"][-1]["job_id"], "f" * 24)
        self.assertNotEqual(ledger["entries"][0]["job_id"], f"{0:024x}")

    def test_120_file_batch_never_overlaps_worker_calls(self):
        class SequentialResource(FakeResource):
            def __init__(self):
                super().__init__()
                self.active = False

            def run_in_service(self, *, command, unit, **kwargs):
                self.assert_not_active()
                self.active = True
                try:
                    return super().run_in_service(command=command, unit=unit, **kwargs)
                finally:
                    self.active = False

            def assert_not_active(self):
                if self.active:
                    raise AssertionError("worker calls overlapped")

        for index in range(120):
            self.pdf(f"fixture-{index:03d}.pdf", f"pdf-{index}".encode())
        resource = SequentialResource()
        result = BatchSupervisor(self.runtime, self.state, self.output, resource,
                                 worker_limits="test").run(
            enumerate_pdfs(self.root), ["safe-worker"], False)
        self.assertEqual(result, 0)
        self.assertEqual(len(resource.calls), 120)


if __name__ == "__main__":
    unittest.main()

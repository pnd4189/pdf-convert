#!/usr/bin/env python3
"""One-file bounded PDF pipeline used by the capped batch supervisor.

The process is intentionally a controller only.  Every expensive command is
submitted to ``resource_service.run_in_service``; the controller retains only
one slice manifest/report at a time and deletes a successful slice workspace
before the next one starts.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.atomic_state import write_json_atomic
from lib.resource_evidence import (attach_to_provenance, is_complete,
                                    record as record_resource_evidence)
from lib.batch_policy import (
    BATCH_RUNTIME_SECONDS,
    CONTEXT_OUTPUT_BYTES,
    CONTEXT_PNG_BYTES,
    CONTEXT_PROMPT_BYTES,
    AGY_STATE_BYTES,
    AGY_STATE_FILES,
    FILE_RUNTIME_SECONDS,
    FAILED_JOB_RECOVERY_BYTES,
    FINAL_OUTPUT_BYTES,
    MODEL_LOG_BYTES,
    PAGE_MARKDOWN_BYTES,
    PIXELS_PER_PAGE,
    PIXELS_PER_SLICE,
    RECOVERY_RESERVE_BYTES,
    SESSION_LAUNCHES_PER_BATCH,
    SESSION_LAUNCHES_PER_FILE,
    SESSION_LAUNCHES_PER_SLICE,
    MAX_METADATA_PAGES,
    MERGE_ELEMENTS,
    MERGE_INPUT_BYTES,
    SLICE_OUTPUT_BYTES,
    policy_fingerprint,
)
from lib.resource_policy import ServiceLimits, compute_resource_limits, estimate_context_budget
from lib.resource_service import (
    ResourceBackendError,
    assert_current_service,
    current_memory_ancestors,
    parent_unit_properties,
    run_in_service,
    vision_sandbox_properties,
)
from step3_merge import validate_output_artifact


class PipelineError(RuntimeError):
    """A file cannot safely progress or needs a resumable checkpoint."""


class StageFailure(PipelineError):
    """A bounded service failed and may be retried for the active slice."""


class SliceOutputFailure(StageFailure):
    """A fresh model session returned an incomplete or invalid page set."""


class ContentFailure(PipelineError):
    """A bounded model/content failure that is safe to skip in folder mode."""


VISION_SOURCE_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:\s*(.*?)\s+sha256=([0-9a-fA-F]{64})\s*-->", re.IGNORECASE
)
PIPELINE_VERSION = 5


def _json(path: Path) -> dict:
    limit = 64 * 1024 * 1024
    if path.is_symlink() or not path.is_file():
        raise PipelineError(f"JSON contract is missing, symlinked, or exceeds its bound: {path}")
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise PipelineError(f"JSON contract is missing, symlinked, or exceeds its bound: {path}")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PipelineError(f"invalid JSON contract: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PipelineError(f"JSON contract is not an object: {path}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _remove_tree(path: Path) -> None:
    if path.is_symlink():
        raise PipelineError(f"refusing to remove symlinked runtime path: {path}")
    if path.exists():
        shutil.rmtree(path)


def _runtime_job_path(job_id: str, state_dir: Path | None = None) -> Path:
    if not re.fullmatch(r"[0-9a-f]{24}", job_id):
        raise PipelineError("job id is not a canonical 24-character hex value")
    if state_dir is not None:
        workspace_root = state_dir.resolve(strict=True).parent.parent / "work"
        workspace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if workspace_root.is_symlink() or workspace_root.stat().st_uid != os.getuid():
            raise PipelineError("durable workspace root is not a private user-owned directory")
        os.chmod(workspace_root, 0o700)
        return workspace_root / job_id
    runtime_root = Path(os.environ["XDG_RUNTIME_DIR"]).resolve(strict=True)
    return runtime_root / "pdf-convert" / "jobs" / job_id


def _check_deadline(deadline: float) -> None:
    if not math.isfinite(deadline) or deadline <= 0 or time.time() >= deadline:
        raise PipelineError("per-file wall-clock budget exhausted")


def _disk_headroom(path: Path, required: int, stage: str) -> None:
    try:
        free = shutil.disk_usage(path).free
    except OSError as error:
        raise PipelineError(f"cannot inspect disk headroom before {stage}: {error}") from error
    if free < required:
        raise PipelineError(f"insufficient disk headroom before {stage}: free={free}, required={required}")


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root, followlinks=False):
        for name in files:
            total += (Path(directory) / name).lstat().st_size
    return total


def _reserve_batch_launch(path: Path, owner: str) -> None:
    """Atomically consume one launch from the supervisor-owned batch ledger."""
    if path.is_symlink() or not path.is_absolute():
        raise PipelineError("batch session budget path is unsafe")
    lock_path = path.with_name(f".{path.name}.lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            budget = _json(path)
        except PipelineError as error:
            raise PipelineError(f"batch session budget is missing or invalid: {error}") from error
        if (budget.get("version") != 3 or budget.get("owner") != owner
                or type(budget.get("limit")) is not int
                or budget.get("limit") != SESSION_LAUNCHES_PER_BATCH
                or budget.get("status") != "running"
                or not isinstance(budget.get("batch_key"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", budget["batch_key"])):
            raise PipelineError("batch session budget identity or limit mismatch")
        started_value = budget.get("started_at")
        deadline_value = budget.get("deadline")
        if (type(started_value) not in {int, float} or isinstance(started_value, bool)
                or type(deadline_value) not in {int, float} or isinstance(deadline_value, bool)):
            raise PipelineError("batch session budget deadline is invalid")
        try:
            started = float(started_value)
            deadline = float(deadline_value)
        except (OverflowError, TypeError, ValueError) as error:
            raise PipelineError("batch session budget deadline is invalid") from error
        now = time.time()
        if (not math.isfinite(started) or not math.isfinite(deadline) or started <= 0
                or started > now
                or abs(deadline - started - BATCH_RUNTIME_SECONDS) > 0.001
                or now >= deadline):
            raise PipelineError("batch wall-clock budget exhausted")
        used = budget.get("used")
        remaining = budget.get("remaining")
        if (type(used) is not int or type(remaining) is not int or used < 0
                or used >= SESSION_LAUNCHES_PER_BATCH
                or remaining != SESSION_LAUNCHES_PER_BATCH - used):
            raise PipelineError("batch session-launch budget exhausted")
        budget.update({"used": used + 1, "remaining": SESSION_LAUNCHES_PER_BATCH - used - 1,
                       "updated_at": time.time()})
        write_json_atomic(path, budget)


def _slice_output_check(md_dir: Path, log_file: Path, expected_ids: list[str]) -> None:
    if md_dir.is_symlink() or not md_dir.is_dir():
        raise SliceOutputFailure("agy markdown directory is symlinked or not a directory")
    if log_file.is_symlink() or not log_file.is_file() or log_file.stat().st_size > MODEL_LOG_BYTES:
        raise SliceOutputFailure(f"agy log exceeds the {MODEL_LOG_BYTES}-byte file cap")
    expected_names = {f"page_{page_id}.md" for page_id in expected_ids}
    actual_names: set[str] = set()
    total = 0
    with os.scandir(md_dir) as entries:
        for entry in entries:
            if len(actual_names) >= 64:
                raise SliceOutputFailure("slice writable directory exceeds the 64-entry cap")
            if entry.name in actual_names:
                raise SliceOutputFailure(f"duplicate agy output name: {entry.name}")
            actual_names.add(entry.name)
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False) or entry.name not in expected_names:
                raise SliceOutputFailure(f"unexpected agy output in slice directory: {entry.name}")
            size = entry.stat(follow_symlinks=False).st_size
            if size > PAGE_MARKDOWN_BYTES:
                raise SliceOutputFailure(f"page output exceeds the {PAGE_MARKDOWN_BYTES}-byte cap: {entry.name}")
            total += size
    if total > SLICE_OUTPUT_BYTES:
        raise SliceOutputFailure(f"slice output exceeds the {SLICE_OUTPUT_BYTES}-byte cap")
    if actual_names != expected_names:
        raise SliceOutputFailure("agy did not produce the exact expected page set")


def _record_attempt(state_dir: Path, slice_id: str, attempt: int, *, error: str | None = None,
                    report: dict | None = None) -> None:
    path = state_dir / "attempt-history.json"
    history = _json(path).get("attempts", []) if path.is_file() else []
    if not isinstance(history, list):
        raise PipelineError("attempt history is malformed")
    summary = {"slice_id": slice_id, "attempt": attempt, "updated_at": time.time()}
    if error:
        summary["error"] = error[:500]
    if report:
        missing_pages = report.get("missing_pages", [])
        if not isinstance(missing_pages, list):
            raise PipelineError("QA report missing-page ledger is malformed")
        summary.update({"hard_issue_count": int(report.get("hard_issue_count", 0)),
                        "soft_issue_count": int(report.get("soft_issue_count", 0)),
                        "missing_pages": missing_pages[:32],
                        "overall_status": report.get("overall_status")})
    history = [*history, summary][-3:]
    write_json_atomic(path, {"version": 1, "attempts": history})


def _canonical_page_ready(path: Path, binding: dict, expected_hash: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        content_hash = _sha256(path)
        with path.open("rb") as stream:
            raw = stream.read(PAGE_MARKDOWN_BYTES + 1)
        if len(raw) > PAGE_MARKDOWN_BYTES:
            return False
        content = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    marker = VISION_SOURCE_RE.search(content)
    expected_path = Path(str(binding.get("png_path", binding.get("png_name", ""))))
    return (content_hash == expected_hash and marker is not None and expected_path.is_absolute()
            and Path(marker.group(1).strip()).resolve(strict=False) == expected_path.resolve(strict=False)
            and marker.group(2).lower() == str(binding.get("png_sha256", "")).lower())


def _safe_name(value: str) -> str:
    result = "".join(char if char.isalnum() or char in "._-" else "-" for char in value)
    return result.strip("-")[:48] or "document"


def _limits(stage: str) -> tuple[ServiceLimits, int]:
    total = 0
    available = 0
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        key, value, *_ = line.split()
        if key == "MemTotal:":
            total = int(value) * 1024
        elif key == "MemAvailable:":
            available = int(value) * 1024
    try:
        ancestors = current_memory_ancestors()
    except (OSError, ResourceBackendError, RuntimeError, ValueError) as error:
        raise PipelineError(f"cannot verify ancestor cgroup headroom: {error}") from error
    configured_cap = os.environ.get("PDF_AGGREGATE_MEMORY_MAX")
    try:
        user_cap = int(configured_cap) if configured_cap else None
    except ValueError as error:
        raise PipelineError("PDF_AGGREGATE_MEMORY_MAX is invalid") from error
    policy = compute_resource_limits(mem_total=total, mem_available=available, stage=stage,
                                     ancestors=ancestors, user_cap=user_cap, frozen_cap=True)
    if not policy.safe or policy.worker is None or policy.aggregate_memory_max is None:
        raise PipelineError(policy.reason or "unsafe worker resource policy")
    return policy.worker, policy.aggregate_memory_max


def _validate_metadata_manifest(manifest: dict, source_sha256: str) -> tuple[dict, int]:
    """Validate bounded metadata before any page range or pixmap allocation."""
    page_count = manifest.get("page_count")
    page_mapping = manifest.get("page_mapping")
    if (not manifest.get("pdf_vision_only") or type(page_count) is not int
            or page_count <= 0 or page_count > MAX_METADATA_PAGES
            or manifest.get("source_sha256") != source_sha256
            or not isinstance(page_mapping, list) or len(page_mapping) != page_count):
        raise PipelineError("safe worker received an invalid PDF metadata manifest")
    slices = manifest.get("slices", [])
    if not isinstance(slices, list) or len(slices) > MAX_METADATA_PAGES:
        raise PipelineError("PDF metadata slice ledger exceeds its bound")
    for index, row in enumerate(page_mapping):
        if not isinstance(row, dict) or row.get("source_page") != index + 1 or row.get("page_id") != index:
            raise PipelineError("PDF metadata page mapping is not sequential")
        try:
            width = float(row["width_points"])
            height = float(row["height_points"])
        except (KeyError, TypeError, ValueError) as error:
            raise PipelineError("PDF metadata page dimensions are invalid") from error
        if not math.isfinite(width) or not math.isfinite(height) or not 0 < width <= 1_000_000 or not 0 < height <= 1_000_000:
            raise PipelineError("PDF metadata page dimensions exceed the safe bound")
    profile = manifest.get("render_profile")
    if not isinstance(profile, dict):
        raise PipelineError("PDF render profile is missing")
    try:
        pixel_budget = int(profile["pixel_budget"])
        slice_pixel_budget = int(profile["slice_pixel_budget"])
        dpi = int(profile["dpi"])
        slice_size = int(profile["slice_size"])
    except (KeyError, TypeError, ValueError) as error:
        raise PipelineError("PDF render profile is invalid") from error
    if (pixel_budget != PIXELS_PER_PAGE or slice_pixel_budget != PIXELS_PER_SLICE
            or dpi not in {150, 200, 250, 300} or not 1 <= slice_size <= 4):
        raise PipelineError("PDF render profile exceeds the frozen safety policy")
    return profile, page_count


def _run_stage(command: list[str], *, unit: str, owner: str, stage: str, cwd: Path,
               env: dict[str, str] | None = None, extra: tuple[str, ...] = (),
               accepted: tuple[int, ...] = (0,), aggregate: int | None = None,
               evidence_path: Path | None = None):
    service_limits, safe_aggregate = _limits(stage)
    properties = list(extra)
    parent_unit = os.environ.get("PDF_PARENT_UNIT")
    if parent_unit:
        try:
            properties.extend(parent_unit_properties(parent_unit))
        except ValueError as exc:
            raise PipelineError(f"invalid parent service binding: {exc}") from exc
    try:
        result = run_in_service(command, unit, owner, service_limits, cwd=cwd, env=env,
                                extra_properties=tuple(properties), acceptable_exit_codes=accepted,
                                aggregate_memory_max=aggregate or safe_aggregate)
    except (OSError, ResourceBackendError, RuntimeError, TimeoutError, ValueError) as exc:
        raise StageFailure(f"{stage} service failed to start/collect: {exc}") from exc
    if evidence_path is not None:
        try:
            record_resource_evidence(evidence_path, stage, result)
        except (OSError, TypeError, ValueError) as exc:
            raise StageFailure(f"{stage} resource evidence could not be persisted: {exc}") from exc
    if not result.success or not result.cgroup_empty:
        raise StageFailure(f"{stage} service failed: {result.reason or result.result}")
    return result


def _load_template(slice_id: str, start: int, end: int, png: Path, md: Path, render_manifest: Path,
                   expected_hash: str | None = None) -> str:
    template_path = SCRIPT_DIR / "ade_prompt_vision.txt"
    try:
        with template_path.open("rb") as source:
            raw = source.read(CONTEXT_PROMPT_BYTES + 1)
        if len(raw) > CONTEXT_PROMPT_BYTES:
            raise PipelineError("vision prompt template exceeds the 64 KiB context ceiling")
        if expected_hash and hashlib.sha256(raw).hexdigest() != expected_hash:
            raise PipelineError("vision prompt changed during the file lifecycle")
        template = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise PipelineError(f"vision prompt template is invalid: {error}") from error
    replacements = {
        "__SLICE_ID__": slice_id, "__SOURCE_START__": str(start), "__SOURCE_END__": str(end),
        "__PNG_DIR__": str(png.resolve()), "__MD_DIR__": str(md.resolve()),
        "__RENDER_MANIFEST__": str(render_manifest.resolve()),
    }
    for key, value in replacements.items():
        template = template.replace(key, value)
    if len(template.encode("utf-8")) > CONTEXT_PROMPT_BYTES:
        raise PipelineError("slice prompt exceeds the 64 KiB context ceiling")
    return template


def _validate_vertex_gate_url() -> str:
    """Enforce local vertex-gate routing (http://127.0.0.1:8795); never call agy.real -p or Google directly."""
    from vertex_gate_vision import DEFAULT_GATE_URL, GateStopError, _validate_gate_url

    raw_url = os.environ.get("PDF_VERTEX_GATE_URL", DEFAULT_GATE_URL)
    try:
        return _validate_gate_url(raw_url)
    except GateStopError as exc:
        raise PipelineError(str(exc)) from exc


def _build_slice_scaffolds(source: Path, rendered: dict, scaffold_dir: Path) -> None:
    """Compute per-page CV layout scaffolds for one slice and attach scaffold_path bindings."""
    import fitz
    from lib.cv_grounding import analyze_page_image, write_scaffold_json

    scaffold_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    doc = fitz.open(source)
    try:
        for item in rendered.get("rendered_pages", []):
            pid = int(item["page_id"])
            scaffold = analyze_page_image(
                item["png_path"],
                page_id=pid,
                pdf_path=source,
                page_index=pid,
                use_ocr=True,
                pdf_doc=doc,
            )
            scaf_path = scaffold_dir / f"page_{pid}.scaffold.json"
            write_scaffold_json(scaffold, scaf_path)
            item["scaffold_path"] = str(scaf_path.resolve())
    finally:
        doc.close()


def _venv_bind_root() -> tuple[Path, ...]:
    """Expose the Python venv read-only inside ProtectHome=tmpfs if sys.executable lives under $HOME."""
    exe = Path(sys.executable).resolve()
    home = Path.home().resolve()
    try:
        exe.relative_to(home)
    except ValueError:
        return ()
    # Bind the virtualenv root (two levels up from .../bin/python3) read-only so imports work
    # without exposing ~/.gemini or Google credentials.
    venv_root = exe.parent.parent
    return (venv_root,) if venv_root.is_dir() else ()


def _user_manager_paths() -> tuple[Path, Path]:
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if not raw:
        raise PipelineError("XDG_RUNTIME_DIR is required to isolate the user manager")
    runtime = Path(raw).resolve(strict=True)
    info = runtime.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PipelineError("XDG_RUNTIME_DIR is not private and user-owned")
    bus = runtime / "bus"
    systemd_runtime = runtime / "systemd"
    private_socket = systemd_runtime / "private"
    if (not stat.S_ISSOCK(bus.stat().st_mode) or not systemd_runtime.is_dir()
            or not stat.S_ISSOCK(private_socket.stat().st_mode)):
        raise PipelineError("user-manager sockets cannot be identified for sandbox isolation")
    return bus, systemd_runtime


def _copy_atomic(source: Path, destination: Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.part")
    temporary.unlink(missing_ok=True)
    with source.open("rb") as src, temporary.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
        dst.flush()
        os.fsync(dst.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)


def _write_text_atomic(destination: Path, value: str) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.part")
    temporary.unlink(missing_ok=True)
    with temporary.open("x", encoding="utf-8") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)


def _manifest_for_slice(base: dict, slice_id: str, start: int, end: int, render: dict, path: Path) -> dict:
    value = dict(base)
    value.update({"slice_id": slice_id, "pages": list(range(start, end + 1)),
                 "rendered_pages": render.get("rendered_pages", []),
                 "render_manifest": str(path / "png" / "render_manifest.json")})
    return value


def _valid_output(output: Path, provenance: Path, *, source_sha256: str | None = None,
                  expected_page_count: int | None = None,
                  expected_models: list[str] | None = None) -> bool:
    if (not output.is_file() or output.is_symlink() or not provenance.is_file()
            or provenance.is_symlink() or output.stat().st_size == 0
            or output.stat().st_size > FINAL_OUTPUT_BYTES):
        return False
    try:
        sidecar = _json(provenance)
        page_count = int(sidecar.get("page_count", 0))
        schema_version = sidecar.get("schema_version")
        if not (is_complete(sidecar.get("resource_evidence"))
                and sidecar.get("output_sha256") == _sha256(output)
                and page_count > 0
                and schema_version in {"ade_landing_ai_v1", "ade_landing_ai_v2"}
                and int(sidecar.get("pipeline_version", -1)) == PIPELINE_VERSION
                and isinstance(sidecar.get("policy_fingerprint"), str)
                and bool(sidecar.get("policy_fingerprint"))
                and sidecar.get("soft_qa_policy") == os.environ.get("PDF_SOFT_QA_POLICY", "reject")
                and (expected_models is None or sidecar.get("model_set") == expected_models)
                and (expected_page_count is None or page_count == expected_page_count)
                and (source_sha256 is None or sidecar.get("source_sha256") == source_sha256)):
            return False
        validate_output_artifact(output, schema_version=schema_version, page_count=page_count)
        return True
    except (PipelineError, OSError, TypeError, ValueError):
        return False


def _load_file_deadline(state_dir: Path, source_sha256: str) -> float:
    path = state_dir / "runtime-budget.json"
    if path.is_file():
        budget = _json(path)
        if budget.get("version") != 1:
            raise PipelineError("durable file runtime budget version is invalid")
        if budget.get("source_sha256") != source_sha256:
            raise PipelineError("durable file runtime budget belongs to another source")
        if type(budget.get("limit_seconds")) is not int or budget["limit_seconds"] != FILE_RUNTIME_SECONDS:
            raise PipelineError("durable file runtime limit does not match the frozen policy")
        started_value = budget.get("started_at")
        if type(started_value) not in {int, float} or isinstance(started_value, bool):
            raise PipelineError("durable file runtime start time is invalid")
        try:
            started = float(started_value)
        except (OverflowError, TypeError, ValueError) as error:
            raise PipelineError("durable file runtime start time is invalid") from error
        if not math.isfinite(started) or started <= 0:
            raise PipelineError("durable file runtime start time is invalid")
        launches_used = budget.get("launches_used")
        slice_launches = budget.get("slice_launches", {})
        if (type(launches_used) is not int or launches_used < 0
                or launches_used > SESSION_LAUNCHES_PER_FILE
                or not isinstance(slice_launches, dict) or len(slice_launches) > MAX_METADATA_PAGES):
            raise PipelineError("durable file runtime budget counters are invalid")
        for slice_id, count in slice_launches.items():
            if (not isinstance(slice_id, str) or not re.fullmatch(r"slice-[0-9]{5}-[0-9]{5}", slice_id)
                    or type(count) is not int or count < 0 or count > SESSION_LAUNCHES_PER_SLICE):
                raise PipelineError("durable file slice-session ledger is invalid")
    else:
        started = time.time()
        write_json_atomic(path, {"version": 1, "source_sha256": source_sha256,
                                  "started_at": started, "limit_seconds": FILE_RUNTIME_SECONDS,
                                  "launches_used": 0, "slice_launches": {}})
    now = time.time()
    if started <= 0 or started > now or now - started >= FILE_RUNTIME_SECONDS:
        raise PipelineError("per-file wall-clock budget exhausted")
    return started + FILE_RUNTIME_SECONDS


def _reserve_file_launch(state_dir: Path, source_sha256: str, slice_id: str) -> int:
    if not re.fullmatch(r"slice-[0-9]{5}-[0-9]{5}", slice_id):
        raise PipelineError("slice session identity is invalid")
    path = state_dir / "runtime-budget.json"
    lock_path = state_dir / ".runtime-budget.lock"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        budget = _json(path)
        if (budget.get("version") != 1
                or budget.get("source_sha256") != source_sha256
                or type(budget.get("limit_seconds")) is not int
                or budget.get("limit_seconds") != FILE_RUNTIME_SECONDS):
            raise PipelineError("file session budget belongs to another source")
        started_value = budget.get("started_at")
        if type(started_value) not in {int, float} or isinstance(started_value, bool):
            raise PipelineError("file runtime start time is invalid")
        try:
            started = float(started_value)
        except (OverflowError, TypeError, ValueError) as error:
            raise PipelineError("file runtime start time is invalid") from error
        now = time.time()
        if (not math.isfinite(started) or started <= 0 or started > now
                or now - started >= FILE_RUNTIME_SECONDS):
            raise PipelineError("per-file wall-clock budget exhausted")
        used = budget.get("launches_used")
        if type(used) is not int or used < 0 or used > SESSION_LAUNCHES_PER_FILE:
            raise PipelineError("per-file agy session-launch ledger is invalid")
        slice_launches = budget.get("slice_launches", {})
        if not isinstance(slice_launches, dict) or len(slice_launches) > MAX_METADATA_PAGES:
            raise PipelineError("file slice-session ledger is malformed")
        for existing_slice, existing_count in slice_launches.items():
            if (not isinstance(existing_slice, str)
                    or not re.fullmatch(r"slice-[0-9]{5}-[0-9]{5}", existing_slice)
                    or type(existing_count) is not int
                    or existing_count < 0
                    or existing_count > SESSION_LAUNCHES_PER_SLICE):
                raise PipelineError("slice session-launch ledger is invalid")
        slice_used = slice_launches.get(slice_id, 0)
        if type(slice_used) is not int:
            raise PipelineError("slice session-launch ledger is invalid")
        if slice_used < 0 or slice_used > SESSION_LAUNCHES_PER_SLICE:
            raise PipelineError("slice session-launch ledger is invalid")
        if used >= SESSION_LAUNCHES_PER_FILE:
            raise PipelineError("per-file agy session-launch budget exhausted")
        if slice_used >= SESSION_LAUNCHES_PER_SLICE:
            raise PipelineError(f"slice {slice_id} session-launch budget exhausted")
        slice_launches[slice_id] = slice_used + 1
        budget.update({"launches_used": used + 1, "slice_launches": slice_launches,
                       "updated_at": time.time()})
        write_json_atomic(path, budget)
        return slice_used + 1


def _new_resume(source_sha256: str, page_count: int, policy: str) -> dict:
    return {"version": 2, "source_sha256": source_sha256, "page_count": page_count,
            "policy_fingerprint": policy, "pages": {}}


def _load_resume(state_dir: Path, canonical: Path, source_sha256: str, page_count: int,
                 policy: str) -> dict:
    if canonical.is_symlink():
        raise PipelineError(f"canonical page directory is a symlink: {canonical}")
    path = state_dir / "resume.json"
    if path.is_file():
        state = _json(path)
        matches = (state.get("version") == 2 and state.get("source_sha256") == source_sha256
                   and int(state.get("page_count", -1)) == page_count
                   and state.get("policy_fingerprint") == policy)
        if not matches:
            _remove_tree(canonical)
            state = _new_resume(source_sha256, page_count, policy)
    else:
        state = _new_resume(source_sha256, page_count, policy)
    canonical.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected_ids = {str(page_id) for page_id in range(page_count)}
    pages = state.get("pages", {})
    if not isinstance(pages, dict) or len(pages) > MAX_METADATA_PAGES:
        raise PipelineError("resume page ledger is malformed")
    clean: dict[str, dict] = {}
    for page_id, record in pages.items():
        if page_id not in expected_ids or not isinstance(record, dict):
            continue
        binding = record.get("binding")
        page_hash = record.get("markdown_sha256")
        page_path = canonical / f"page_{page_id}.md"
        if isinstance(binding, dict) and isinstance(page_hash, str) and _canonical_page_ready(page_path, binding, page_hash):
            clean[page_id] = {"status": "complete", "binding": binding, "markdown_sha256": page_hash}
        elif page_path.exists() or page_path.is_symlink():
            if page_path.is_symlink():
                raise PipelineError(f"resume page is a symlink: {page_path}")
            page_path.unlink()
    state["pages"] = clean
    write_json_atomic(path, state)
    return state


def _promote_slice(md_dir: Path, canonical: Path, expected_ids: list[str], rendered: dict,
                   resume: dict, resume_path: Path, *, state_quota: int,
                   canonical_scaffolds: Path | None = None) -> None:
    items = rendered.get("rendered_pages", [])
    if not isinstance(items, list) or len(items) != len(expected_ids):
        raise PipelineError("render manifest has an unexpected number of pages")
    bindings = {str(item.get("page_id")): dict(item) for item in items}
    if set(bindings) != set(expected_ids):
        raise PipelineError("render manifest does not cover the exact slice page set")
    replacement_delta = 0
    for page_id in expected_ids:
        source_page = md_dir / f"page_{page_id}.md"
        destination = canonical / source_page.name
        replacement_delta += source_page.stat().st_size
        if destination.is_file() and not destination.is_symlink():
            replacement_delta -= destination.stat().st_size
    if _tree_bytes(canonical.parent) + replacement_delta > state_quota:
        raise PipelineError("per-job retained checkpoint quota would be exceeded")
    promoted: dict[str, dict] = {}
    if canonical_scaffolds is not None:
        canonical_scaffolds.mkdir(mode=0o700, parents=True, exist_ok=True)
    for page_id in expected_ids:
        page = md_dir / f"page_{page_id}.md"
        if page.is_symlink() or not page.is_file() or page.stat().st_size > PAGE_MARKDOWN_BYTES:
            raise PipelineError(f"QA passed without a bounded page_{page_id}.md")
        destination = canonical / page.name
        _copy_atomic(page, destination)
        binding = bindings[page_id]
        scaf_src = binding.get("scaffold_path")
        if canonical_scaffolds is not None and scaf_src and Path(str(scaf_src)).is_file():
            scaf_dst = canonical_scaffolds / f"page_{page_id}.scaffold.json"
            _copy_atomic(Path(str(scaf_src)), scaf_dst)
            binding["scaffold_path"] = str(scaf_dst.resolve())
        promoted[page_id] = {"status": "complete", "binding": binding,
                             "markdown_sha256": _sha256(destination)}
    resume["pages"].update(promoted)
    write_json_atomic(resume_path, resume)


def run_file(source: Path, state_dir: Path, output_dir: Path, *, owner: str, job_id: str,
             output_name: str, source_basename: str, batch_budget_file: Path | None = None,
             fail_fast: bool = False) -> int:
    source = source.resolve(strict=True)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_name = _safe_name(output_name)
    final_output = output_dir / f"{output_name}.json"
    provenance = output_dir / f"{output_name}.provenance.json"
    source_sha256 = _sha256(source)
    primary_model = os.environ.get("PDF_VERTEX_MODEL") or os.environ.get("PDF_MODEL") or "gemini-2.5-pro"
    models = [primary_model]
    fallback = os.environ.get("PDF_FALLBACK")
    if fallback:
        models.append(fallback)
    if any(not isinstance(model, str) or not model or len(model) > 128 for model in models):
        raise PipelineError("PDF model names must be non-empty and at most 128 characters")
    if _valid_output(final_output, provenance, source_sha256=source_sha256, expected_models=models):
        return 0
    if batch_budget_file is None:
        raise PipelineError("supervisor batch session budget is required")
    deadline = _load_file_deadline(state_dir, source_sha256)
    runtime_job = _runtime_job_path(job_id, state_dir)
    if runtime_job.exists() or runtime_job.is_symlink():
        _remove_tree(runtime_job)
    runtime_job.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence_path = state_dir / "resource-evidence.json"
    temp_root = runtime_job / "prepare"
    temp_root.mkdir(mode=0o700, exist_ok=False)
    prepare_env = {"PDF_CONVERT_SOURCE_SCRIPT_DIR": str(SCRIPT_DIR),
                   "PDF_CONVERT_TEMP_ROOT": str(temp_root), "PDF_OUTPUT_DIR": str(output_dir)}
    prepare_name = _safe_name(f"{output_name}-{job_id[:8]}")
    _run_stage(["bash", str(SCRIPT_DIR / "prepare_native_workspace.sh"), str(source),
                "--name", prepare_name, "--keep-temp"], unit=f"{job_id[:18]}-prepare",
               owner=owner, stage="prepare", cwd=runtime_job, env=prepare_env,
               evidence_path=evidence_path)
    _check_deadline(deadline)
    manifest_path = temp_root / f"pdf_convert_{prepare_name}" / "native_manifest.json"
    base_manifest = _json(manifest_path)
    profile, page_count = _validate_metadata_manifest(base_manifest, source_sha256)
    pages_per_slice = int(profile["slice_size"])
    dpi = int(profile["dpi"])
    minimum_launches = math.ceil(page_count / pages_per_slice)
    if minimum_launches > SESSION_LAUNCHES_PER_FILE:
        raise PipelineError(
            f"PDF requires at least {minimum_launches} slice sessions, above the "
            f"per-file limit of {SESSION_LAUNCHES_PER_FILE}; split the PDF before retrying"
        )
    gate_url = _validate_vertex_gate_url()
    vertex_project = os.environ.get("PDF_VERTEX_PROJECT", "project-b32d133a-6dcb-493e-b0a")
    extractor_script = SCRIPT_DIR / "vertex_gate_vision.py"
    extractor_hash = _sha256(extractor_script)
    prompt_hash = _sha256(SCRIPT_DIR / "ade_prompt_vision.txt")
    soft_policy = os.environ.get("PDF_SOFT_QA_POLICY", "reject")
    if soft_policy not in {"reject", "allow-with-warning"}:
        raise PipelineError("PDF_SOFT_QA_POLICY must be reject or allow-with-warning")
    aggregate_cap = os.environ.get("PDF_AGGREGATE_MEMORY_MAX", "unset")
    pipeline_policy = policy_fingerprint(model_set=models, dpi=dpi, slice_size=pages_per_slice,
                                         policy_version=PIPELINE_VERSION, prompt_sha256=prompt_hash,
                                         extractor_sha256=extractor_hash, soft_qa_policy=soft_policy,
                                         aggregate_memory_max=aggregate_cap,
                                         pixel_budget=int(profile.get("pixel_budget", 20_000_000)),
                                         slice_pixel_budget=int(profile.get("slice_pixel_budget", 40_000_000)),
                                         context_limits={"prompt": CONTEXT_PROMPT_BYTES,
                                                         "png": CONTEXT_PNG_BYTES,
                                                         "output": CONTEXT_OUTPUT_BYTES},
                                         state_limits={"files": AGY_STATE_FILES, "bytes": AGY_STATE_BYTES},
                                         merge_limits={"input_bytes": MERGE_INPUT_BYTES,
                                                       "elements": MERGE_ELEMENTS},
                                         session_limits={"slice": SESSION_LAUNCHES_PER_SLICE,
                                                         "file": SESSION_LAUNCHES_PER_FILE,
                                                         "batch": SESSION_LAUNCHES_PER_BATCH},
                                         runtime_limits={"file": FILE_RUNTIME_SECONDS,
                                                         "batch": BATCH_RUNTIME_SECONDS},
                                         gate_url=gate_url,
                                         sandbox_profile="vertex-gate-af-inet-v2")
    canonical = state_dir / "pages"
    canonical_scaffolds = state_dir / "scaffolds"
    resume_path = state_dir / "resume.json"
    resume = _load_resume(state_dir, canonical, source_sha256, page_count, pipeline_policy)
    resume_lock = threading.Lock()
    # Vertex-gate rule: NEVER run concurrent thread pools against http://127.0.0.1:8795.
    # Always process slices strictly sequentially.

    def _process_slice(start: int) -> None:
        """Process one slice (pages start..end) via CV scaffold + local vertex-gate inside cgroups."""
        _check_deadline(deadline)
        end = min(page_count, start + pages_per_slice - 1)
        slice_id = f"slice-{start:05d}-{end:05d}"
        expected_ids = [str(page - 1) for page in range(start, end + 1)]
        with resume_lock:
            if all(page_id in resume["pages"] for page_id in expected_ids):
                return
        previous_signature = None
        completed = False
        for attempt in range(1, SESSION_LAUNCHES_PER_SLICE + 1):
            _check_deadline(deadline)
            slice_dir = runtime_job / slice_id / f"attempt-{attempt}"
            if slice_dir.exists() or slice_dir.is_symlink():
                _remove_tree(slice_dir)
            png_dir, md_dir, scaf_dir = slice_dir / "png", slice_dir / "md", slice_dir / "scaffolds"
            png_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            md_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            scaf_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            page_rows = base_manifest.get("page_mapping", [])[start - 1:end]
            if len(page_rows) != len(expected_ids):
                raise PipelineError("PDF metadata page mapping is incomplete")
            estimated_pixels = sum(
                math.ceil(float(row["width_points"]) * dpi / 72)
                * math.ceil(float(row["height_points"]) * dpi / 72)
                for row in page_rows
            )
            disk_reserve = RECOVERY_RESERVE_BYTES
            _disk_headroom(png_dir, disk_reserve + estimated_pixels * 4 + SLICE_OUTPUT_BYTES
                           + MODEL_LOG_BYTES + 64 * 1024**2, "render")
            render_unit = f"{job_id[:12]}-{start:05d}-render-{attempt}"
            _run_stage([sys.executable, str(SCRIPT_DIR / "step1.5_render_pages.py"),
                        "--source", str(source), "--output-dir", str(png_dir),
                        "--metadata-manifest", str(manifest_path),
                        "--start-page", str(start), "--end-page", str(end), "--dpi", str(dpi),
                        "--pixel-budget", str(int(profile.get("pixel_budget", 20_000_000))),
                       "--slice-pixel-budget", str(int(profile.get("slice_pixel_budget", 40_000_000))),
                       "--encoded-budget", str(CONTEXT_PNG_BYTES), "--disk-reserve-bytes", str(disk_reserve)],
                       unit=render_unit, owner=owner, stage="render", cwd=slice_dir,
                       evidence_path=evidence_path)
            render_manifest = png_dir / "render_manifest.json"
            rendered = _json(render_manifest)
            render_items = rendered.get("rendered_pages", [])
            if not isinstance(render_items, list) or len(render_items) != len(expected_ids):
                raise PipelineError("renderer did not return the exact slice page set")
            for item in render_items:
                render_path = Path(str(item.get("png_path", "")))
                if (not render_path.is_absolute() or render_path.resolve(strict=False).parent != png_dir.resolve()
                        or not render_path.is_file() or render_path.is_symlink()
                        or int(item.get("png_bytes", -1)) != render_path.stat().st_size
                        or item.get("png_sha256") != _sha256(render_path)):
                    raise PipelineError("renderer returned an invalid PNG binding")
            # Build deterministic CV layout scaffolds before vision extraction (C2 + v3.1 parity)
            _build_slice_scaffolds(source, rendered, scaf_dir)
            write_json_atomic(render_manifest, rendered)

            slice_manifest = _manifest_for_slice(base_manifest, slice_id, start, end, rendered, slice_dir)
            slice_manifest["source_basename"] = source_basename
            slice_manifest["policy_fingerprint"] = pipeline_policy
            slice_manifest["md_dir"] = str(md_dir.resolve())
            slice_manifest["scaffold_dir"] = str(scaf_dir.resolve())
            slice_manifest_path = slice_dir / "native_manifest.json"
            write_json_atomic(slice_manifest_path, slice_manifest)
            png_bytes = sum(int(item.get("png_bytes", 0)) for item in rendered.get("rendered_pages", []))
            prompt = _load_template(slice_id, start, end, png_dir, md_dir, render_manifest, prompt_hash)
            context_check = estimate_context_budget(
                prompt_utf8_bytes=len(prompt.encode("utf-8")), png_bytes=png_bytes,
                model_output_bytes=min(CONTEXT_OUTPUT_BYTES,
                                       PAGE_MARKDOWN_BYTES * len(expected_ids)),
            )
            if not context_check.safe:
                raise PipelineError(context_check.reason or "slice context budget is unsafe")
            _reserve_batch_launch(batch_budget_file, owner)
            session_attempt = _reserve_file_launch(state_dir, source_sha256, slice_id)
            _check_deadline(deadline)
            if _sha256(extractor_script) != extractor_hash:
                raise PipelineError("vertex_gate_vision.py changed during the file lifecycle")
            log_file = slice_dir / "vision.log"
            log_file.touch(mode=0o600, exist_ok=True)
            os.chmod(log_file, 0o600)
            model_arg = models[(session_attempt - 1) % len(models)]
            vision_command = [
                sys.executable, str(extractor_script),
                "--manifest", str(slice_manifest_path),
                "--md-dir", str(md_dir),
                "--model", model_arg,
                "--gate-url", gate_url,
                "--project", vertex_project,
                "--overwrite",
            ]
            user_bus, user_systemd = _user_manager_paths()
            sandbox = vision_sandbox_properties(
                read_only_paths=(png_dir, scaf_dir, slice_manifest_path),
                read_write_paths=(md_dir, log_file),
                bind_read_only_paths=(SCRIPT_DIR, *_venv_bind_root()),
                inaccessible_paths=(source, state_dir, output_dir, batch_budget_file,
                                    user_bus, user_systemd),
            ) + (f"LimitFSIZE={AGY_STATE_BYTES}",)
            vision_env = {
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/dev/null",
                "PDF_VERTEX_GATE_URL": gate_url,
                "PDF_VERTEX_PROJECT": vertex_project,
                "PDF_VERTEX_MODEL": model_arg,
            }
            try:
                v_res = _run_stage(
                    vision_command, unit=f"{job_id[:12]}-{start:05d}-vision-{attempt}", owner=owner,
                    stage="vision", cwd=slice_dir,
                    env=vision_env, extra=sandbox, accepted=(0, 2), evidence_path=evidence_path,
                )
                if getattr(v_res, "exit_status", 0) == 2:
                    # Exit 2 = GateStopError (423 stopped / 429 daily cap / 400 / 403) -> hard halt, NEVER retry!
                    raise PipelineError("vertex-gate halted conversion (HTTP 423/429/400/403); stopping without retry")
                _slice_output_check(md_dir, log_file, expected_ids)
            except StageFailure as error:
                _record_attempt(state_dir, slice_id, attempt, error=str(error))
                _remove_tree(slice_dir)
                if attempt == SESSION_LAUNCHES_PER_SLICE:
                    raise ContentFailure(str(error)) from error
                continue
            report_path = slice_dir / "qa_report.json"
            _disk_headroom(slice_dir, disk_reserve + PAGE_MARKDOWN_BYTES * len(expected_ids)
                           + MODEL_LOG_BYTES + 2 * 1024**2, "QA")
            try:
                _run_stage([sys.executable, str(SCRIPT_DIR / "step2.75_qa_sweep.py"), "--md-dir", str(md_dir),
                            "--manifest", str(slice_manifest_path), "--report", str(report_path),
                            "--soft-policy", soft_policy], unit=f"{job_id[:12]}-{start:05d}-qa-{attempt}",
                           owner=owner, stage="qa", cwd=slice_dir, accepted=(0, 1, 2),
                           evidence_path=evidence_path)
            except StageFailure as error:
                _record_attempt(state_dir, slice_id, attempt, error=str(error))
                _remove_tree(slice_dir)
                if attempt == SESSION_LAUNCHES_PER_SLICE:
                    raise
                continue
            report = _json(report_path)
            signature = json.dumps({"hard": report.get("hard_issue_count"), "missing": report.get("missing_pages"),
                                    "soft": report.get("soft_issue_count")}, sort_keys=True)
            if report.get("hard_issue_count") or report.get("overall_status") == "SOFT_REJECT":
                _record_attempt(state_dir, slice_id, attempt, report=report)
                _remove_tree(slice_dir)
                if signature == previous_signature and attempt >= 2:
                    raise ContentFailure(f"slice {slice_id} made no QA progress")
                previous_signature = signature
                continue
            if report.get("overall_status") not in {"PASS", "PASS_WITH_WARNINGS"}:
                raise PipelineError(f"slice {slice_id} returned an unknown QA status")
            with resume_lock:
                _promote_slice(md_dir, canonical, expected_ids, rendered, resume, resume_path,
                               state_quota=int(base_manifest.get("source_bytes", source.stat().st_size))
                                           + FAILED_JOB_RECOVERY_BYTES,
                               canonical_scaffolds=canonical_scaffolds)
            _remove_tree(slice_dir.parent)
            completed = True
            break
        if not completed:
            raise ContentFailure(f"slice {slice_id} exhausted bounded attempts")

    for start in range(1, page_count + 1, pages_per_slice):
        _process_slice(start)

    expected_all = {str(page_id) for page_id in range(page_count)}
    if set(resume["pages"]) != expected_all:
        raise PipelineError("resume ledger does not contain every validated page")
    if _sha256(source) != source_sha256:
        raise PipelineError("immutable source snapshot changed during processing")
    rendered_pages = [resume["pages"][page_id]["binding"] for page_id in sorted(resume["pages"], key=int)]
    _disk_headroom(state_dir, RECOVERY_RESERVE_BYTES + 2 * 1024**2, "merge state")
    _disk_headroom(output_dir, RECOVERY_RESERVE_BYTES + 2 * FINAL_OUTPUT_BYTES + 2 * 1024**2,
                   "merge output")
    final_manifest = dict(base_manifest)
    final_manifest.update({"pipeline_version": PIPELINE_VERSION, "source_basename": source_basename,
                           "pages": list(range(1, page_count + 1)), "model_set": models,
                           "render_dpi": dpi, "slice_size": pages_per_slice,
                           "soft_qa_policy": soft_policy,
                           "rendered_pages": rendered_pages, "md_dir": str(canonical),
                           "scaffold_dir": str(canonical_scaffolds),
                           "policy_fingerprint": pipeline_policy})
    final_manifest_path = state_dir / "final_manifest.json"
    write_json_atomic(final_manifest_path, final_manifest)
    merge_cmd = [
        sys.executable, str(SCRIPT_DIR / "step3_merge.py"), "--name", output_name,
        "--md-dir", str(canonical), "--manifest", str(final_manifest_path),
        "--scaffold-dir", str(canonical_scaffolds), "--output-dir", str(output_dir),
    ]
    if os.environ.get("PDF_EXPORT_V2") == "1":
        merge_cmd.append("--export-v2")
    _run_stage(merge_cmd, unit=f"{job_id[:12]}-merge", owner=owner,
               stage="merge", cwd=state_dir, extra=(f"LimitFSIZE={FINAL_OUTPUT_BYTES}",),
               evidence_path=evidence_path)
    try:
        attach_to_provenance(provenance, evidence_path)
    except (OSError, TypeError, ValueError) as error:
        raise PipelineError(f"resource evidence could not be attached to provenance: {error}") from error
    if not _valid_output(final_output, provenance, source_sha256=source_sha256, expected_models=models,
                         expected_page_count=page_count):
        raise PipelineError("merge returned success without a validated final/provenance pair")
    _remove_tree(runtime_job)
    (state_dir / "source.pdf").unlink(missing_ok=True)
    _remove_tree(canonical)
    _remove_tree(canonical_scaffolds)
    for path in (state_dir / "final_manifest.json", state_dir / "resume.json",
                 state_dir / "runtime-budget.json", state_dir / "attempt-history.json",
                 evidence_path):
        path.unlink(missing_ok=True)
    (state_dir / ".runtime-budget.lock").unlink(missing_ok=True)
    return 0


def _require_file_worker_context(owner: str, job_id: str) -> None:
    """Reject direct execution unless the controller itself has the file-worker cap."""
    if not re.fullmatch(r"[0-9a-f]{24}", job_id):
        raise PipelineError("job id is not a canonical 24-character hex value")
    expected_unit = f"pdfc-{owner}-{job_id[:12]}-worker.service"
    if os.environ.get("PDF_PARENT_UNIT") != expected_unit:
        raise PipelineError("file worker parent-unit identity is missing or mismatched")
    limits, _ = _limits("file")
    try:
        assert_current_service(expected_unit, maximum_memory=limits.memory_max)
    except (OSError, ResourceBackendError, RuntimeError, ValueError) as error:
        raise PipelineError(f"file worker service attestation failed: {error}") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bounded one-file PDF worker")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output-name", required=True)
    parser.add_argument("--source-basename", required=True)
    parser.add_argument("--batch-budget-file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        _require_file_worker_context(args.owner, args.job_id)
        return run_file(args.source, args.state_dir, args.output_dir, owner=args.owner, job_id=args.job_id,
                        output_name=args.output_name, source_basename=args.source_basename,
                        batch_budget_file=args.batch_budget_file)
    except Exception as exc:
        try:
            runtime_job = _runtime_job_path(args.job_id, args.state_dir)
            if runtime_job.exists() or runtime_job.is_symlink():
                _remove_tree(runtime_job)
        except (OSError, PipelineError):
            pass
        try:
            args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_json_atomic(args.state_dir / "failure.json", {
                "version": 1, "job_id": args.job_id,
                "classification": "content" if isinstance(exc, ContentFailure) else "safety",
                "reason": str(exc)[:1000], "updated_at": time.time()
            })
        except OSError:
            pass
        print(f"safe PDF worker: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

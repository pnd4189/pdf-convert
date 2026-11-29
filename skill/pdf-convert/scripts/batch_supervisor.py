#!/usr/bin/env python3
"""Fail-closed, sequential controller for supervised PDF batch jobs.

This module deliberately does not render PDFs or start agy.  Those commands are
Phase 3/4 workers and must be supplied to ``resource_service.run_in_service``;
keeping process creation at that boundary makes an uncapped fallback impossible.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import signal
import shutil
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from lib.job_identity import IdentityError, create_source_snapshot, safe_slug, source_fingerprint
from lib.batch_policy import (
    BATCH_RUNTIME_SECONDS,
    CONTEXT_OUTPUT_BYTES,
    CONTEXT_PNG_BYTES,
    CONTEXT_PROMPT_BYTES,
    AGY_STATE_BYTES,
    AGY_STATE_FILES,
    FAILED_JOB_RECOVERY_BYTES,
    FINAL_OUTPUT_BYTES,
    MAX_METADATA_PAGES,
    RECOVERY_RESERVE_BYTES,
    RETAINED_STATE_QUOTA_BYTES,
    SESSION_LAUNCHES_PER_BATCH,
    SESSION_LAUNCHES_PER_FILE,
    SESSION_LAUNCHES_PER_SLICE,
)
from lib.resource_evidence import is_complete
from lib.resource_service import parent_unit_properties
from step3_merge import validate_output_artifact

PIPELINE_VERSION = 5
COMPLETION_LEDGER_MAX_ENTRIES = 1_000
COMPLETION_LEDGER_MAX_BYTES = 64 * 1024**2
DRY_RUN_PLAN_MAX_BYTES = 16 * 1024**2
BATCH_BUDGET_MAX_BYTES = 16 * 1024**2
BATCH_BUDGET_MAX_ENTRIES = 256


class SafetyError(RuntimeError):
    """A safety invariant could not be proven."""


@dataclass(frozen=True)
class Job:
    source: Path
    inode: int
    device: int
    digest: str
    job_id: str


def _require_private_runtime(runtime: str | None = None) -> Path:
    value = runtime or os.environ.get("XDG_RUNTIME_DIR")
    if not value:
        raise SafetyError("XDG_RUNTIME_DIR is required; refusing shared /tmp fallback")
    root = Path(value)
    if not root.is_absolute():
        raise SafetyError("XDG_RUNTIME_DIR must be absolute")
    canonical = Path(f"/run/user/{os.getuid()}")
    try:
        if root.resolve(strict=True) != canonical.resolve(strict=True):
            raise SafetyError("XDG_RUNTIME_DIR must be the canonical systemd user runtime directory")
    except OSError as error:
        raise SafetyError(f"canonical systemd runtime directory is unavailable: {error}") from error
    try:
        info = root.stat()
    except OSError as error:
        raise SafetyError(f"XDG_RUNTIME_DIR is unavailable: {root}: {error}") from error
    if not root.is_dir() or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077):
        raise SafetyError("XDG_RUNTIME_DIR must be an owned, private (0700) directory")
    if not os.access(root, os.W_OK | os.X_OK):
        raise SafetyError("XDG_RUNTIME_DIR is not writable")
    for socket_path in (root / "bus", root / "systemd" / "private"):
        try:
            socket_info = socket_path.stat()
        except OSError as error:
            raise SafetyError(f"XDG_RUNTIME_DIR does not expose the user manager socket: {error}") from error
        if not stat.S_ISSOCK(socket_info.st_mode) or socket_info.st_uid != os.getuid():
            raise SafetyError("XDG_RUNTIME_DIR user-manager sockets are not owned Unix sockets")
    return root.resolve(strict=True)


def _open_supervisor_lock(runtime_root: Path):
    lock_dir = runtime_root / "pdf-convert" / "locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if lock_dir.is_symlink() or lock_dir.stat().st_uid != os.getuid():
        raise SafetyError("supervisor lock directory is not a private user-owned directory")
    os.chmod(lock_dir, 0o700)
    lock_path = lock_dir / "supervisor.lock"
    if lock_path.is_symlink():
        raise SafetyError("supervisor lock file may not be a symlink")
    lock = lock_path.open("a+")
    os.chmod(lock_path, 0o600)
    return lock


def _safe_root(value: str | None, default: Path, label: str) -> Path:
    candidate = Path(value).expanduser() if value else default
    if not candidate.is_absolute():
        raise SafetyError(f"{label} must be an absolute path")
    candidate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if candidate.exists() and candidate.is_symlink():
        raise SafetyError(f"{label} may not be a symlink")
    candidate.mkdir(mode=0o700, exist_ok=True)
    resolved = candidate.resolve(strict=True)
    info = resolved.stat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode):
        raise SafetyError(f"{label} must be an owned directory")
    if stat.S_IMODE(info.st_mode) & 0o022:
        os.chmod(resolved, 0o700)
        if stat.S_IMODE(resolved.stat().st_mode) & 0o022:
            raise SafetyError(f"{label} must not be group/world writable")
    return resolved


def resolve_roots(cwd: Path | None = None) -> tuple[Path, Path]:
    cwd = (cwd or Path.cwd()).resolve()
    state_default = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "pdf-convert"
    state_root = _safe_root(os.environ.get("PDF_STATE_ROOT"), state_default, "PDF_STATE_ROOT")
    output_root = _safe_root(os.environ.get("PDF_OUTPUT_DIR"), cwd / "pdf-convert-output", "PDF_OUTPUT_DIR")
    if (state_root == output_root or state_root in output_root.parents
            or output_root in state_root.parents):
        raise SafetyError("PDF_STATE_ROOT and PDF_OUTPUT_DIR must not overlap")
    return state_root, output_root


def enumerate_pdfs(folder: Path) -> tuple[Path, ...]:
    """Take one pinned, raw-filename-byte ordered filesystem snapshot."""
    root = folder.resolve(strict=True)
    if not root.is_dir():
        raise SafetyError(f"not a directory: {folder}")
    paths: list[Path] = []
    for entry in root.iterdir():
        if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() != ".pdf":
            continue
        paths.append(entry)
        if len(paths) > SESSION_LAUNCHES_PER_BATCH:
            raise SafetyError(
                f"folder contains more than the {SESSION_LAUNCHES_PER_BATCH}-file batch limit"
            )
    return tuple(sorted(paths, key=lambda path: os.fsencode(path.name)))


def make_job(source: Path) -> Job:
    if source.suffix.lower() != ".pdf":
        raise SafetyError(f"not a PDF file: {source}")
    try:
        fingerprint = source_fingerprint(source)
    except IdentityError as error:
        raise SafetyError(str(error)) from error
    canonical = Path(fingerprint["path"])
    digest = fingerprint["sha256"]
    job_id = _job_id(canonical, fingerprint["dev"], fingerprint["ino"], digest)
    return Job(canonical, fingerprint["ino"], fingerprint["dev"], digest,
               job_id)


def _job_id(source: Path, device: int, inode: int, digest: str) -> str:
    identity = f"{source}\0{device}\0{inode}\0{digest}".encode()
    return hashlib.sha256(identity).hexdigest()[:24]


def _write_json(path: Path, value: dict[str, Any]) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as handle:
            os.chmod(temp, 0o600)
            json.dump(value, handle, sort_keys=True, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


def _read_json_object(path: Path, label: str, *, max_bytes: int = 1 * 1024 * 1024) -> dict[str, Any]:
    if max_bytes <= 0 or path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
        raise SafetyError(f"{label} is missing, symlinked, or exceeds its byte cap")
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise SafetyError(f"{label} exceeds its byte cap")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SafetyError(f"{label} is invalid: {error}") from error
    if not isinstance(value, dict):
        raise SafetyError(f"{label} is not a JSON object")
    return value


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _valid_output_pair(output: Path, provenance: Path, *, source_sha256: str | None = None,
                       expected_models: list[str] | None = None) -> bool:
    if (not output.is_file() or output.is_symlink() or not provenance.is_file()
            or provenance.is_symlink() or output.stat().st_size == 0
            or output.stat().st_size > FINAL_OUTPUT_BYTES
            or provenance.stat().st_size > 1 * 1024 * 1024):
        return False
    try:
        sidecar = _read_json_object(provenance, "provenance sidecar")
        page_count = int(sidecar.get("page_count", 0))
        schema_version = sidecar.get("schema_version")
        if not (isinstance(sidecar, dict)
                and is_complete(sidecar.get("resource_evidence"))
                and sidecar.get("output_sha256") == _hash_file(output)
                and page_count > 0
                and schema_version in {"ade_landing_ai_v1", "ade_landing_ai_v2"}
                and int(sidecar.get("pipeline_version", -1)) == PIPELINE_VERSION
                and bool(sidecar.get("policy_fingerprint"))
                and sidecar.get("soft_qa_policy") == os.environ.get("PDF_SOFT_QA_POLICY", "reject")
                and (expected_models is None or sidecar.get("model_set") == expected_models)
                and (source_sha256 is None or sidecar.get("source_sha256") == source_sha256)):
            return False
        validate_output_artifact(output, schema_version=schema_version, page_count=page_count)
        return True
    except (SafetyError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root, followlinks=False):
        for name in files:
            try:
                total += (Path(directory) / name).lstat().st_size
            except OSError:
                continue
    return total


def _ensure_snapshot_headroom(source: Path, state_root: Path, output_root: Path) -> None:
    try:
        source_bytes = source.stat().st_size
        state_free = shutil.disk_usage(state_root).free
        output_free = shutil.disk_usage(output_root).free
        same_filesystem = state_root.stat().st_dev == output_root.stat().st_dev
    except OSError as error:
        raise SafetyError(f"cannot inspect source/disk headroom: {error}") from error
    retained = _tree_bytes(state_root / "jobs") if (state_root / "jobs").is_dir() else 0
    if retained + source_bytes + FAILED_JOB_RECOVERY_BYTES > RETAINED_STATE_QUOTA_BYTES:
        raise SafetyError("retained failed-job quota would be exceeded; prune state before continuing")
    state_required = source_bytes + FAILED_JOB_RECOVERY_BYTES + RECOVERY_RESERVE_BYTES
    output_required = 2 * FINAL_OUTPUT_BYTES + RECOVERY_RESERVE_BYTES + 2 * 1024**2
    if same_filesystem:
        required = state_required + 2 * FINAL_OUTPUT_BYTES + 2 * 1024**2
        if state_free < required:
            raise SafetyError(
                f"insufficient shared disk headroom before source snapshot: free={state_free}, required={required}"
            )
    else:
        if state_free < state_required:
            raise SafetyError(
                f"insufficient state disk headroom before source snapshot: free={state_free}, required={state_required}"
            )
        if output_free < output_required:
            raise SafetyError(
                f"insufficient output disk headroom before source snapshot: free={output_free}, required={output_required}"
            )


def _clear_completed_job_state(state_root: Path, job_id: str) -> None:
    """Remove one exact completed job root after its final pair is verified."""
    if not re.fullmatch(r"[0-9a-f]{24}", job_id):
        raise SafetyError("completed job id is not canonical")
    jobs_root = state_root / "jobs"
    job_dir = jobs_root / job_id
    if not job_dir.exists() and not job_dir.is_symlink():
        return
    if job_dir.is_symlink() or not job_dir.is_dir():
        raise SafetyError(f"completed job state is unsafe: {job_dir}")
    if job_dir.parent.resolve(strict=True) != jobs_root.resolve(strict=True):
        raise SafetyError(f"completed job state escaped its root: {job_dir}")
    shutil.rmtree(job_dir)


def _record_completion(state_root: Path, job: Job, output: Path, *, skipped: bool) -> None:
    """Append one bounded metadata-only success record under the global lock."""
    path = state_root / "completion-ledger.json"
    if path.is_symlink():
        raise SafetyError(f"completion ledger is a symlink: {path}")
    if path.is_file():
        if path.stat().st_size > COMPLETION_LEDGER_MAX_BYTES:
            raise SafetyError("completion ledger exceeds its byte cap")
        try:
            ledger = _read_json_object(path, "completion ledger", max_bytes=COMPLETION_LEDGER_MAX_BYTES)
        except (OSError, SafetyError, json.JSONDecodeError) as error:
            raise SafetyError(f"completion ledger is invalid: {error}") from error
        entries = ledger.get("entries")
        if ledger.get("version") != 1 or not isinstance(entries, list):
            raise SafetyError("completion ledger contract is invalid")
        if len(entries) > COMPLETION_LEDGER_MAX_ENTRIES:
            raise SafetyError("completion ledger exceeds its entry cap")
    else:
        entries = []
    record = {"job_id": job.job_id, "source_sha256": job.digest, "output": str(output),
              "skipped": skipped, "updated_at": time.time()}
    entries = [entry for entry in entries
               if isinstance(entry, dict) and entry.get("job_id") != job.job_id]
    entries.append(record)
    entries = entries[-COMPLETION_LEDGER_MAX_ENTRIES:]
    while entries:
        payload = {"version": 1, "entries": entries}
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        if len(encoded) <= COMPLETION_LEDGER_MAX_BYTES:
            _write_json(path, payload)
            return
        entries.pop(0)
    raise SafetyError("completion ledger entry exceeds its byte cap")


def _invocation_record(mode: str | None, target: Path | None,
                       sources: Iterable[Path] | None) -> dict[str, str]:
    if mode in {"file", "folder"}:
        if target is None:
            raise SafetyError("batch invocation target is missing")
        resolved = target.resolve(strict=True)
        if mode == "file" and (not resolved.is_file() or resolved.suffix.lower() != ".pdf"):
            raise SafetyError(f"batch invocation is not a PDF file: {resolved}")
        if mode == "folder" and not resolved.is_dir():
            raise SafetyError(f"batch invocation is not a folder: {resolved}")
        return {"mode": mode, "target": str(resolved)}
    if mode is not None:
        raise SafetyError("batch invocation mode is invalid")
    queue = tuple(sources or ())
    digest = hashlib.sha256()
    for source in queue:
        digest.update(str(source.resolve(strict=False)).encode("utf-8", "surrogateescape"))
        digest.update(b"\n")
    return {"mode": "queue", "target": digest.hexdigest()}


def _queue_payload(jobs: Iterable[Job]) -> list[dict[str, Any]]:
    return [{"path": str(job.source), "sha256": job.digest, "device": job.device,
             "inode": job.inode, "job_id": job.job_id} for job in jobs]


def _batch_identity(invocation: dict[str, str], queue: list[dict[str, Any]]) -> str:
    encoded = json.dumps({"invocation": invocation, "queue": queue}, sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _iter_legacy_batch_entries(state_root: Path):
    root = state_root / "batches"
    if not root.exists() and not root.is_symlink():
        return
    if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid():
        raise SafetyError("legacy durable batch budget root is unsafe")
    allowed = re.compile(
        r"(?:[0-9a-f]{64}\.json|\.[0-9a-f]{64}\.json\.lock|"
        r"\.[0-9a-f]{64}\.json\.[0-9a-f]{32}\.tmp)"
    )
    with os.scandir(root) as children:
        for entry in children:
            if (entry.is_symlink() or not entry.is_file(follow_symlinks=False)
                    or not allowed.fullmatch(entry.name)):
                raise SafetyError(f"legacy durable batch budget entry is unsafe: {entry.name}")
            yield Path(entry.path)


def _legacy_batch_entries(state_root: Path, *, limit: int = 1) -> tuple[Path, ...]:
    """Inspect only a bounded prefix when deciding whether migration is needed."""
    entries: list[Path] = []
    for path in _iter_legacy_batch_entries(state_root):
        entries.append(path)
        if limit is not None and len(entries) >= limit:
            break
    return tuple(entries)


def _validate_batch_budget(value: dict[str, Any]) -> tuple[dict[str, str], tuple[Job, ...]]:
    if (value.get("version") != 3
            or type(value.get("limit")) is not int
            or value.get("limit") != SESSION_LAUNCHES_PER_BATCH
            or value.get("status") not in {"running", "aborted"}
            or not isinstance(value.get("owner"), str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", value["owner"])):
        raise SafetyError("durable active-batch contract is invalid")
    invocation = value.get("invocation")
    if (not isinstance(invocation, dict)
            or set(invocation) != {"mode", "target"}
            or invocation.get("mode") not in {"file", "folder", "queue"}
            or not isinstance(invocation.get("target"), str)
            or not invocation["target"] or len(invocation["target"]) > 4096):
        raise SafetyError("durable active-batch invocation is invalid")
    if invocation["mode"] == "queue":
        if not re.fullmatch(r"[0-9a-f]{64}", invocation["target"]):
            raise SafetyError("durable active-batch queue target is invalid")
    elif not Path(invocation["target"]).is_absolute():
        raise SafetyError("durable active-batch target is not absolute")
    raw_queue = value.get("queue")
    if not isinstance(raw_queue, list) or not 0 < len(raw_queue) <= SESSION_LAUNCHES_PER_BATCH:
        raise SafetyError("durable active-batch queue exceeds its bound")
    jobs: list[Job] = []
    seen_paths: set[str] = set()
    for entry in raw_queue:
        if not isinstance(entry, dict) or set(entry) != {
            "path", "sha256", "device", "inode", "job_id"
        }:
            raise SafetyError("durable active-batch queue entry is invalid")
        path_text = entry.get("path")
        digest = entry.get("sha256")
        device = entry.get("device")
        inode = entry.get("inode")
        job_id = entry.get("job_id")
        if (not isinstance(path_text, str) or not path_text or len(path_text) > 4096
                or not Path(path_text).is_absolute() or path_text in seen_paths
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(device) is not int or device < 0
                or type(inode) is not int or inode < 0
                or not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{24}", job_id)):
            raise SafetyError("durable active-batch queue values are invalid")
        source = Path(path_text)
        if job_id != _job_id(source, device, inode, digest):
            raise SafetyError("durable active-batch job identity is invalid")
        seen_paths.add(path_text)
        jobs.append(Job(source, inode, device, digest, job_id))
    queue = _queue_payload(jobs)
    if value.get("batch_key") != _batch_identity(invocation, queue):
        raise SafetyError("durable active-batch identity is invalid")
    started_value = value.get("started_at")
    deadline_value = value.get("deadline")
    if (type(started_value) not in {int, float} or isinstance(started_value, bool)
            or type(deadline_value) not in {int, float} or isinstance(deadline_value, bool)):
        raise SafetyError("durable batch session budget fields are invalid")
    try:
        started = float(started_value)
        deadline = float(deadline_value)
    except (OverflowError, TypeError, ValueError) as error:
        raise SafetyError("durable batch session budget fields are invalid") from error
    used = value.get("used")
    remaining = value.get("remaining")
    if (not math.isfinite(started) or not math.isfinite(deadline) or started <= 0
            or started > time.time()
            or abs(deadline - started - BATCH_RUNTIME_SECONDS) > 0.001
            or type(used) is not int or type(remaining) is not int
            or used < 0 or used > SESSION_LAUNCHES_PER_BATCH
            or remaining != SESSION_LAUNCHES_PER_BATCH - used):
        raise SafetyError("durable active-batch values are invalid")
    return invocation, tuple(jobs)


def _open_batch_budget(state_root: Path, owner: str, sources: Iterable[Path] | None,
                       *, invocation_mode: str | None = None,
                       invocation_target: Path | None = None) -> tuple[Path, float, tuple[Job, ...]]:
    """Load one pinned active queue or atomically create it for a new invocation."""
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state_root.is_symlink() or state_root.stat().st_uid != os.getuid():
        raise SafetyError("durable state root is unsafe")
    os.chmod(state_root, 0o700)
    requested = _invocation_record(invocation_mode, invocation_target, sources)
    path = state_root / "active-batch.json"
    if path.is_symlink():
        raise SafetyError("durable active-batch ledger may not be a symlink")
    if _legacy_batch_entries(state_root):
        raise SafetyError(
            "legacy durable batch ledgers require explicit prune before conversion"
        )
    now = time.time()
    if path.exists():
        if not path.is_file() or path.stat().st_size > BATCH_BUDGET_MAX_BYTES:
            raise SafetyError("durable active-batch ledger is unsafe or exceeds its byte cap")
        value = _read_json_object(path, "durable active-batch ledger",
                                  max_bytes=BATCH_BUDGET_MAX_BYTES)
        invocation, jobs = _validate_batch_budget(value)
        if invocation != requested:
            raise SafetyError(
                "an unfinished durable batch belongs to another invocation; "
                "resume that target or prune it explicitly"
            )
        if now >= float(value["deadline"]):
            raise SafetyError("durable batch wall-clock budget is exhausted; prune it explicitly")
        for pinned in jobs:
            current = make_job(pinned.source)
            if current != pinned:
                raise SafetyError(
                    f"pinned batch source content or file identity changed: {pinned.source}"
                )
        value.update({"owner": owner, "status": "running", "updated_at": now})
        _write_json(path, value)
        return path, float(value["deadline"]), jobs
    if sources is None:
        if invocation_mode == "file" and invocation_target is not None:
            source_queue = (invocation_target.resolve(strict=True),)
        elif invocation_mode == "folder" and invocation_target is not None:
            source_queue = enumerate_pdfs(invocation_target)
        else:
            raise SafetyError("new batch queue is missing")
    else:
        source_queue = tuple(sources)
    if not source_queue:
        raise SafetyError("no PDF files found")
    jobs = tuple(make_job(source) for source in source_queue)
    if requested["mode"] == "file":
        if len(jobs) != 1 or str(jobs[0].source) != requested["target"]:
            raise SafetyError("file batch queue does not match its invocation target")
    elif requested["mode"] == "folder":
        target = Path(requested["target"])
        if any(job.source.parent != target for job in jobs):
            raise SafetyError("folder batch queue escaped its invocation target")
    queue = _queue_payload(jobs)
    batch_key = _batch_identity(requested, queue)
    deadline = now + BATCH_RUNTIME_SECONDS
    value = {"version": 3, "batch_key": batch_key, "owner": owner,
                       "status": "running", "limit": SESSION_LAUNCHES_PER_BATCH,
                       "used": 0, "remaining": SESSION_LAUNCHES_PER_BATCH,
                       "started_at": now, "deadline": deadline, "updated_at": now,
                       "invocation": requested, "queue": queue}
    if len(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")) > BATCH_BUDGET_MAX_BYTES:
        raise SafetyError("durable active-batch ledger exceeds its byte cap")
    _write_json(path, value)
    return path, deadline, jobs


def _mark_batch_aborted(path: Path) -> None:
    if not path.exists() or path.is_symlink():
        return
    value = _read_json_object(path, "durable batch session budget", max_bytes=BATCH_BUDGET_MAX_BYTES)
    if value.get("status") == "running":
        value.update({"status": "aborted", "updated_at": time.time()})
        _write_json(path, value)


def _clear_stale_workspaces(runtime_root: Path, state_root: Path) -> None:
    """Remove only canonical job-ID workspaces while the global lock is held."""
    for root in (runtime_root / "pdf-convert" / "jobs", state_root / "work"):
        if root.is_symlink():
            raise SafetyError(f"workspace root is a symlink: {root}")
        if not root.exists():
            continue
        if root.stat().st_uid != os.getuid() or not root.is_dir():
            raise SafetyError(f"workspace root is not a user-owned directory: {root}")
        for path in root.iterdir():
            if not re.fullmatch(r"[0-9a-f]{24}", path.name):
                continue
            if path.is_symlink() or not path.is_dir():
                raise SafetyError(f"canonical workspace entry is unsafe: {path}")
            shutil.rmtree(path)
    batch_root = runtime_root / "pdf-convert" / "batches"
    if batch_root.is_symlink():
        raise SafetyError(f"workspace root is a symlink: {batch_root}")
    if batch_root.exists():
        if not batch_root.is_dir() or batch_root.stat().st_uid != os.getuid():
            raise SafetyError(f"workspace root is not a user-owned directory: {batch_root}")
        for path in batch_root.iterdir():
            if path.name.startswith("."):
                continue
            if path.is_symlink() or not path.is_dir() or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", path.name):
                raise SafetyError(f"canonical batch workspace entry is unsafe: {path}")
            shutil.rmtree(path)


def _reconcile_stale_jobs(state_root: Path) -> None:
    """Turn abandoned running claims into resumable checkpoints after a crash."""
    jobs_root = state_root / "jobs"
    if not jobs_root.exists():
        return
    if jobs_root.is_symlink() or not jobs_root.is_dir():
        raise SafetyError(f"job state root is unsafe: {jobs_root}")
    for job_dir in jobs_root.iterdir():
        if not re.fullmatch(r"[0-9a-f]{24}", job_dir.name):
            continue
        if job_dir.is_symlink() or not job_dir.is_dir():
            raise SafetyError(f"job state entry is unsafe: {job_dir}")
        checkpoint = job_dir / "checkpoint.json"
        if checkpoint.is_symlink() or not checkpoint.is_file() or checkpoint.stat().st_size > 1 * 1024 * 1024:
            continue
        try:
            value = _read_json_object(checkpoint, "stale job checkpoint")
        except (OSError, SafetyError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("status") == "running":
            value.update({"status": "aborted", "reason": "previous supervisor lease was recovered",
                          "updated_at": time.time()})
            _write_json(checkpoint, value)


def _configured_models() -> list[str]:
    primary = os.environ.get("PDF_MODEL") or "agy-native"
    models = [primary]
    fallback = os.environ.get("PDF_FALLBACK")
    if fallback:
        models.append(fallback)
    return models


def prune_state(runtime_root: Path, state_root: Path, *, older_than: int, max_bytes: int,
                dry_run: bool, confirmed: bool) -> dict[str, int]:
    """Prune inactive failed jobs and explicitly abandoned batch ledgers."""
    if older_than < 0 or max_bytes < 0:
        raise SafetyError("prune thresholds must be non-negative")
    if not dry_run and not confirmed:
        raise SafetyError("prune requires --yes unless --dry-run is used")
    jobs_root = state_root / "jobs"
    jobs_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lease_path = state_root / "owner-lease.json"
    active_jobs: set[str] = set()
    if lease_path.exists() or lease_path.is_symlink():
        lease = _read_json_object(lease_path, "owner lease")
        if lease.get("status") == "running":
            jobs = lease.get("jobs", [])
            if not isinstance(jobs, list) or len(jobs) > SESSION_LAUNCHES_PER_BATCH:
                raise SafetyError("owner lease job list is invalid")
            active_jobs = {str(item) for item in jobs}
    now = time.time()
    with _open_supervisor_lock(runtime_root) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SafetyError("cannot prune while a pdf-convert supervisor is active") from error
        batch_paths: list[Path] = []
        active_batch = state_root / "active-batch.json"
        active_lock = active_batch.with_name(f".{active_batch.name}.lock")
        if active_batch.exists() or active_batch.is_symlink():
            if (active_batch.is_symlink() or not active_batch.is_file()
                    or active_batch.stat().st_uid != os.getuid()):
                raise SafetyError("active-batch prune target is unsafe")
            modified = active_batch.stat().st_mtime
            try:
                value = _read_json_object(
                    active_batch, "active-batch prune ledger",
                    max_bytes=BATCH_BUDGET_MAX_BYTES,
                )
                modified = max(modified, float(value.get("updated_at", modified)))
            except (OSError, SafetyError, TypeError, ValueError):
                pass
            if now - modified >= older_than:
                batch_paths.append(active_batch)
                if active_lock.exists() or active_lock.is_symlink():
                    if (active_lock.is_symlink() or not active_lock.is_file()
                            or active_lock.stat().st_uid != os.getuid()):
                        raise SafetyError("active-batch lock prune target is unsafe")
                    batch_paths.append(active_lock)
        elif active_lock.exists() or active_lock.is_symlink():
            if (active_lock.is_symlink() or not active_lock.is_file()
                    or active_lock.stat().st_uid != os.getuid()):
                raise SafetyError("orphan active-batch lock prune target is unsafe")
            if now - active_lock.stat().st_mtime >= older_than:
                batch_paths.append(active_lock)
        for temporary in state_root.glob(".active-batch.json.*.tmp"):
            if (temporary.is_symlink() or not temporary.is_file()
                    or temporary.stat().st_uid != os.getuid()
                    or not re.fullmatch(r"\.active-batch\.json\.[0-9a-f]{32}\.tmp",
                                        temporary.name)):
                raise SafetyError("active-batch temporary prune target is unsafe")
            if now - temporary.stat().st_mtime >= older_than:
                batch_paths.append(temporary)
        legacy_selected = 0
        legacy_root = state_root / "batches"

        def prune_legacy_lock(lock_path: Path) -> None:
            if (lock_path.is_symlink() or not lock_path.is_file()
                    or lock_path.stat().st_uid != os.getuid()):
                raise SafetyError("legacy batch lock prune target is unsafe")
            with lock_path.open("r+") as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise SafetyError(
                        "cannot prune a legacy batch ledger while its worker holds the lock"
                    ) from error
                lock_path.unlink(missing_ok=True)

        for path in _iter_legacy_batch_entries(state_root):
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                continue
            if now - path.stat().st_mtime < older_than:
                continue
            lock_path = path.with_name(f".{path.name}.lock")
            if dry_run:
                legacy_selected += 1
                if lock_path.exists() or lock_path.is_symlink():
                    legacy_selected += 1
            else:
                if lock_path.exists() or lock_path.is_symlink():
                    prune_legacy_lock(lock_path)
                    legacy_selected += 1
                path.unlink(missing_ok=True)
                legacy_selected += 1
        for path in _iter_legacy_batch_entries(state_root):
            if not path.exists():
                continue
            is_temp = path.name.endswith(".tmp")
            is_lock = path.name.endswith(".lock")
            if not (is_temp or is_lock):
                continue
            if is_lock:
                ledger = path.with_name(path.name[1:-5])
                if ledger.exists():
                    continue
            if now - path.stat().st_mtime < older_than:
                continue
            if dry_run:
                legacy_selected += 1
            elif is_lock:
                prune_legacy_lock(path)
                legacy_selected += 1
            else:
                path.unlink(missing_ok=True)
                legacy_selected += 1
        batch_paths = list(dict.fromkeys(batch_paths))
        held_batch_locks = []
        if not dry_run:
            try:
                for path in batch_paths:
                    if not path.name.endswith(".lock"):
                        continue
                    handle = path.open("r+")
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as error:
                        handle.close()
                        raise SafetyError("cannot prune a batch ledger while its worker holds the lock") from error
                    held_batch_locks.append(handle)
                for path in batch_paths:
                    path.unlink(missing_ok=True)
                if legacy_root.is_dir() and not legacy_root.is_symlink():
                    try:
                        legacy_root.rmdir()
                    except OSError:
                        pass
            finally:
                for handle in held_batch_locks:
                    handle.close()
        candidates: list[tuple[Path, float, int]] = []
        for path in jobs_root.iterdir():
            if not path.is_dir() or path.is_symlink() or not re.fullmatch(r"[0-9a-f]{24}", path.name):
                continue
            if path.name in active_jobs:
                continue
            checkpoint = path / "checkpoint.json"
            try:
                if checkpoint.is_symlink() or checkpoint.stat().st_size > 1 * 1024 * 1024:
                    raise OSError("checkpoint is unsafe or exceeds its bound")
                status = _read_json_object(checkpoint, "prune checkpoint").get("status")
                modified = checkpoint.stat().st_mtime
            except (OSError, SafetyError, json.JSONDecodeError):
                status, modified = "failed", path.stat().st_mtime
            if status == "running" or now - modified < older_than:
                continue
            candidates.append((path, modified, _tree_bytes(path)))
        total = sum(size for _, _, size in candidates)
        selected: list[tuple[Path, int]] = []
        for path, _, size in sorted(candidates, key=lambda item: item[1]):
            if total <= max_bytes:
                break
            selected.append((path, size))
            total -= size
        deleted = 0
        for path, size in selected:
            if not dry_run:
                if path.parent.resolve() != jobs_root.resolve():
                    raise SafetyError(f"prune target escaped jobs root: {path}")
                shutil.rmtree(path)
            deleted += size
        report = {"version": 1, "candidate_bytes": sum(item[2] for item in candidates),
                  "selected_bytes": deleted, "selected_jobs": len(selected),
                  "selected_batch_entries": len(batch_paths) + legacy_selected,
                  "remaining_bytes": total, "dry_run": int(dry_run)}
        write_path = state_root / "prune-report.json"
        _write_json(write_path, report)
        return report


class BatchSupervisor:
    def __init__(self, runtime_root: Path, state_root: Path, output_root: Path, resource: Any,
                 worker_limits: Any = None, owner: str | None = None,
                 aggregate_memory_max: int | None = None):
        self.runtime_root = runtime_root
        self.state_root = state_root
        self.output_root = output_root
        self.state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.resource = resource
        self.worker_limits = worker_limits
        self.owner = owner or f"{os.getuid()}-{uuid.uuid4().hex[:12]}"
        self.aggregate_memory_max = aggregate_memory_max
        self.current_unit: str | None = None
        self.stopping = False

    def _checkpoint(self, job: Job, status: str, **extra: Any) -> None:
        job_dir = self.state_root / "jobs" / job.job_id
        job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(job_dir.parent, 0o700)
        os.chmod(job_dir, 0o700)
        _write_json(job_dir / "checkpoint.json", {
            "version": 1, "status": status, "job_id": job.job_id,
            "source": str(job.source), "source_sha256": job.digest,
            "inode": job.inode, "device": job.device, "updated_at": time.time(), **extra,
        })

    def _lease(self, status: str, jobs: Iterable[Job] = (), *, started_at: float | None = None) -> dict[str, Any]:
        return {"version": 1, "owner": self.owner, "status": status,
                "pid": os.getpid(), "heartbeat": time.time(),
                "started_at": started_at,
                "jobs": [job.job_id for job in jobs]}

    def _install_signals(self) -> None:
        def request_stop(signum: int, _frame: Any) -> None:
            self.stopping = True
            if self.current_unit:
                try:
                    self.resource.stop_unit(self.current_unit)
                except Exception:
                    pass
            raise KeyboardInterrupt(f"received signal {signum}")
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)

    def run(self, sources: Iterable[Path] | None, worker_command: list[str] | None,
            fail_fast: bool, *, invocation_mode: str | None = None,
            invocation_target: Path | None = None) -> int:
        source_queue = tuple(sources) if sources is not None else None
        if source_queue == ():
            raise SafetyError("no PDF files found")
        _require_safe_preflight(self.resource)
        lease_path = self.state_root / "owner-lease.json"
        with _open_supervisor_lock(self.runtime_root) as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise SafetyError("another pdf-convert supervisor already owns the user lock") from error
            if lease_path.exists() or lease_path.is_symlink():
                try:
                    previous_lease = _read_json_object(lease_path, "prior supervisor lease")
                    previous_owner = previous_lease.get("owner")
                    if isinstance(previous_owner, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", previous_owner):
                        self.resource.sweep_orphaned_units(owner=previous_owner, lease=previous_lease)
                    elif previous_lease.get("status") == "running":
                        raise SafetyError("prior running lease has no valid owner identity")
                except (OSError, ValueError, json.JSONDecodeError, SafetyError) as error:
                    raise SafetyError(f"cannot safely reconcile prior supervisor lease: {error}") from error
            _clear_stale_workspaces(self.runtime_root, self.state_root)
            _reconcile_stale_jobs(self.state_root)
            dry_plan = self.state_root / "dry-run-plan.json"
            if dry_plan.is_symlink():
                raise SafetyError("dry-run plan is a symlink")
            dry_plan.unlink(missing_ok=True)
            batch_budget, batch_deadline, jobs = _open_batch_budget(
                self.state_root, self.owner, source_queue,
                invocation_mode=invocation_mode, invocation_target=invocation_target,
            )
            batch_started = batch_deadline - BATCH_RUNTIME_SECONDS
            _write_json(lease_path, self._lease("running", started_at=batch_started))
            self._install_signals()
            failures = 0
            current_job: Job | None = None
            batch_finished = False
            try:
                for job in jobs:
                    current_job = job
                    if time.time() >= batch_deadline:
                        self._checkpoint(job, "aborted", reason="batch wall-clock budget exhausted")
                        return 1
                    _write_json(lease_path, self._lease("running", (job,), started_at=batch_started))
                    if self.stopping:
                        self._checkpoint(job, "aborted", reason="signal")
                        return 130
                    if not self._source_unchanged(job):
                        self._checkpoint(job, "failed", reason="source changed before worker launch")
                        failures += 1
                        if fail_fast:
                            return 1
                        continue
                    if not worker_command:
                        self._checkpoint(job, "failed", reason="safe worker is not configured")
                        raise SafetyError("no supervised PDF worker is available; Phase 3 worker is required")
                    output_name = f"{safe_slug(job.source.stem, 24)}-{job.job_id[:12]}"
                    output = self.output_root / f"{output_name}.json"
                    provenance = self.output_root / f"{output_name}.provenance.json"
                    if _valid_output_pair(output, provenance, source_sha256=job.digest,
                                          expected_models=_configured_models()):
                        _clear_completed_job_state(self.state_root, job.job_id)
                        _record_completion(self.state_root, job, output, skipped=True)
                        current_job = None
                        continue
                    if worker_command == ["__SAFE_DEFAULT__"]:
                        _ensure_snapshot_headroom(job.source, self.state_root, self.output_root)
                    job_dir = self.state_root / "jobs" / job.job_id
                    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(job_dir.parent, 0o700)
                    os.chmod(job_dir, 0o700)
                    try:
                        snapshot = create_source_snapshot(job.source, job_dir / "source.pdf")
                    except IdentityError as error:
                        self._checkpoint(job, "failed", reason=str(error))
                        failures += 1
                        if fail_fast:
                            return 1
                        current_job = None
                        continue
                    if snapshot.get("sha256") != job.digest:
                        self._checkpoint(job, "failed", reason="source snapshot fingerprint mismatch")
                        failures += 1
                        if fail_fast:
                            return 1
                        current_job = None
                        continue
                    unit = f"{job.job_id[:12]}-worker"
                    owned_unit = f"pdfc-{self.owner}-{unit}.service"
                    self.current_unit = owned_unit
                    self._checkpoint(job, "running", unit=owned_unit, snapshot_sha256=snapshot["sha256"])
                    if worker_command == ["__SAFE_DEFAULT__"]:
                        command = [sys.executable, str(SCRIPT_DIR / "safe_pdf_pipeline.py"),
                                   "--source", snapshot["snapshot"], "--state-dir", str(job_dir),
                                   "--output-dir", str(self.output_root), "--owner", self.owner,
                                   "--job-id", job.job_id, "--output-name", output_name,
                                   "--source-basename", job.source.name,
                                   "--batch-budget-file", str(batch_budget)]
                    else:
                        command = [*worker_command, snapshot["snapshot"]]
                    allow = ("HOME", "PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "PDF_MODEL",
                             "PDF_FALLBACK", "PDF_TIMEOUT", "PDF_SOFT_QA_POLICY",
                             "PDF_EXPORT_V2", "PDF_PARENT_UNIT", "PDF_AGGREGATE_MEMORY_MAX")
                    worker_env = {key: os.environ[key] for key in allow if key in os.environ}
                    worker_env["PDF_PARENT_UNIT"] = owned_unit
                    worker_limits = self.worker_limits or _worker_limits(stage="file")
                    try:
                        result = self.resource.run_in_service(
                            command=command, unit=unit, owner=self.owner,
                            limits=worker_limits,
                            aggregate_memory_max=self.aggregate_memory_max,
                            env=worker_env,
                            extra_properties=parent_unit_properties(
                                f"pdfc-{self.owner}-supervisor.service"
                            ),
                        )
                    except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError,
                            ValueError) as error:
                        self.resource.stop_unit(owned_unit)
                        self.current_unit = None
                        self._checkpoint(job, "failed", reason=str(error)[:1000], classification="safety")
                        raise SafetyError(f"file worker service failed safely: {error}") from error
                    self.current_unit = None
                    ensure_quiescent = getattr(self.resource, "assert_owner_quiescent", None)
                    if ensure_quiescent:
                        try:
                            ensure_quiescent(self.owner)
                        except Exception as error:
                            raise SafetyError(f"owned stage services did not quiesce: {error}") from error
                    if not self._service_success(result):
                        failure_path = job_dir / "failure.json"
                        failure = {}
                        if failure_path.exists() or failure_path.is_symlink():
                            try:
                                failure = _read_json_object(failure_path, "worker failure checkpoint")
                            except SafetyError:
                                failure = {}
                        classification = failure.get("classification", "safety")
                        reason_text = str(failure.get("reason", "worker failed without a valid checkpoint"))[:1000]
                        self._checkpoint(job, "failed",
                                         result=self._result_summary(result),
                                         reason=reason_text,
                                         classification=classification)
                        failures += 1
                        if worker_command == ["__SAFE_DEFAULT__"] and classification != "content":
                            raise SafetyError(str(failure.get("reason", "safe worker failed without a safety classification")))
                        if fail_fast:
                            return 1
                        current_job = None
                        continue
                    if worker_command == ["__SAFE_DEFAULT__"]:
                        if not _valid_output_pair(output, provenance, source_sha256=job.digest,
                                                  expected_models=_configured_models()):
                            raise SafetyError("safe worker exited without a valid final/provenance pair")
                        _clear_completed_job_state(self.state_root, job.job_id)
                        _record_completion(self.state_root, job, output, skipped=False)
                    else:
                        self._checkpoint(job, "complete", result=self._result_summary(result), output=str(output))
                    current_job = None
                batch_finished = True
                return 1 if failures else 0
            except KeyboardInterrupt:
                if current_job is not None:
                    try:
                        self._checkpoint(current_job, "aborted", reason="signal")
                    except OSError:
                        pass
                return 130
            except Exception as error:
                if current_job is not None:
                    try:
                        self._checkpoint(current_job, "failed", reason=str(error)[:1000],
                                         classification="safety")
                    except OSError:
                        pass
                raise
            finally:
                if self.current_unit:
                    self.resource.stop_unit(self.current_unit)
                _write_json(lease_path, self._lease("stopped", started_at=locals().get("batch_started")))
                if batch_finished:
                    batch_budget.unlink(missing_ok=True)
                    batch_budget.with_name(f".{batch_budget.name}.lock").unlink(missing_ok=True)
                else:
                    try:
                        _mark_batch_aborted(batch_budget)
                    except (OSError, SafetyError):
                        pass
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _source_unchanged(job: Job) -> bool:
        try:
            fingerprint = source_fingerprint(job.source)
        except (IdentityError, OSError):
            return False
        return (fingerprint["ino"], fingerprint["dev"], fingerprint["sha256"]) == (
            job.inode, job.device, job.digest)

    @staticmethod
    def _service_success(result: Any) -> bool:
        if isinstance(result, dict):
            return bool(result.get("success")) and bool(result.get("cgroup_empty"))
        return bool(getattr(result, "success", False)) and bool(getattr(result, "cgroup_empty", False))

    @staticmethod
    def _result_summary(result: Any) -> dict[str, Any]:
        if isinstance(result, dict):
            return {key: result[key] for key in ("success", "cgroup_empty", "unit", "reason") if key in result}
        return {key: getattr(result, key) for key in ("success", "cgroup_empty", "unit", "reason", "result", "exit_status") if hasattr(result, key)}


def _resource_service() -> Any:
    try:
        from lib import resource_service
    except ImportError as error:
        raise SafetyError("resource_service is unavailable; cannot start an uncapped supervisor") from error
    required = ("preflight_resource_backend", "launch_supervisor_service", "wait_for_service",
                "run_in_service", "sweep_orphaned_units", "stop_unit", "assert_owner_quiescent",
                "assert_current_service", "preflight_vision_sandbox")
    missing = [name for name in required if not hasattr(resource_service, name)]
    if missing:
        raise SafetyError(f"resource_service lacks required safe API: {', '.join(missing)}")
    return resource_service


def _require_safe_preflight(resource: Any) -> None:
    for label, probe in (("resource backend", resource.preflight_resource_backend),
                         ("vision sandbox", resource.preflight_vision_sandbox)):
        result = probe()
        safe = result.get("safe", True) if isinstance(result, dict) else getattr(result, "safe", result is not False)
        if not safe:
            reason = result.get("reason") if isinstance(result, dict) else getattr(result, "reason", None)
            raise SafetyError(f"{label} is unsafe: {reason or 'preflight failed'}")


def _memory_info() -> tuple[int, int]:
    fields: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        name, value, *_ = line.split()
        if name in {"MemTotal:", "MemAvailable:"}:
            fields[name[:-1]] = int(value) * 1024
    return fields.get("MemTotal", 0), fields.get("MemAvailable", 0)


def _worker_resource_limits(stage: str = "file", *, frozen_cap: bool = False) -> Any:
    from lib.resource_policy import compute_resource_limits
    from lib.resource_service import current_memory_ancestors
    total, available = _memory_info()
    try:
        ancestors = current_memory_ancestors()
    except (OSError, RuntimeError, ValueError) as error:
        raise SafetyError(f"cannot verify ancestor cgroup headroom: {error}") from error
    configured_cap = os.environ.get("PDF_AGGREGATE_MEMORY_MAX")
    try:
        user_cap = int(configured_cap) if configured_cap else None
    except ValueError as error:
        raise SafetyError("PDF_AGGREGATE_MEMORY_MAX is invalid") from error
    limits = compute_resource_limits(mem_total=total, mem_available=available, stage=stage,
                                     ancestors=ancestors, user_cap=user_cap,
                                     frozen_cap=frozen_cap)
    if not limits.safe or limits.worker is None or limits.aggregate_memory_max is None:
        raise SafetyError(f"unsafe worker resource policy: {limits.reason or 'missing worker limits'}")
    return limits


def _worker_limits(stage: str = "file") -> Any:
    return _worker_resource_limits(stage=stage).worker


def _source_matches(job: Job) -> bool:
    try:
        fingerprint = source_fingerprint(job.source)
    except (IdentityError, OSError):
        return False
    return (fingerprint["ino"], fingerprint["dev"], fingerprint["sha256"]) == (
        job.inode, job.device, job.digest)


def _dry_run_plan(runtime_root: Path, state_root: Path, sources: Iterable[Path], resource: Any,
                  worker_limits: Any, aggregate_memory_max: int, *, fail_fast: bool) -> int:
    """Persist a bounded plan without snapshots, model launches, or final outputs."""
    source_queue = tuple(sources)
    if not source_queue:
        raise SafetyError("no PDF files found")
    _require_safe_preflight(resource)
    with _open_supervisor_lock(runtime_root) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SafetyError("another pdf-convert supervisor already owns the user lock") from error
        try:
            plan_path = state_root / "dry-run-plan.json"
            if plan_path.is_symlink():
                raise SafetyError("dry-run plan is a symlink")
            plan_path.unlink(missing_ok=True)
            plan = {
                "version": 1,
                "mode": "dry-run", "executes_conversion": False,
                "limits": {
                    "aggregate_memory_max": aggregate_memory_max,
                    "worker_memory_max": getattr(worker_limits, "memory_max", None),
                    "prompt_bytes": CONTEXT_PROMPT_BYTES,
                    "png_bytes": CONTEXT_PNG_BYTES,
                    "output_bytes": CONTEXT_OUTPUT_BYTES,
                    "agy_state_bytes": AGY_STATE_BYTES,
                    "agy_state_files": AGY_STATE_FILES,
                    "metadata_pages": MAX_METADATA_PAGES,
                    "launches_per_slice": SESSION_LAUNCHES_PER_SLICE,
                    "launches_per_file": SESSION_LAUNCHES_PER_FILE,
                    "launches_per_batch": SESSION_LAUNCHES_PER_BATCH,
                },
                "files": [],
            }
            renderer_spec = importlib.util.spec_from_file_location(
                "pdf_convert_dry_run_renderer", SCRIPT_DIR / "step1.5_render_pages.py"
            )
            if renderer_spec is None or renderer_spec.loader is None:
                raise SafetyError("bounded renderer is unavailable for dry-run planning")
            renderer = importlib.util.module_from_spec(renderer_spec)
            renderer_spec.loader.exec_module(renderer)
            failures = 0
            for source in source_queue:
                try:
                    job = make_job(source)
                    metadata = renderer.inspect_pdf(job.source)
                    if metadata.get("source_sha256") != job.digest or not _source_matches(job):
                        raise SafetyError("source changed while building the dry-run plan")
                    profile = renderer.choose_render_profile(metadata)
                    minimum_launches = math.ceil(metadata["page_count"] / profile["slice_size"])
                    blocked = minimum_launches > SESSION_LAUNCHES_PER_FILE
                    if blocked:
                        failures += 1
                    plan["files"].append({
                        "source": str(job.source), "bytes": metadata["source_bytes"],
                        "pages": metadata["page_count"], "dpi": profile["dpi"],
                        "slice_size": profile["slice_size"],
                        "minimum_launches": minimum_launches,
                        "status": "blocked" if blocked else "ready",
                        "reason": (f"requires more than {SESSION_LAUNCHES_PER_FILE} fresh sessions; split the PDF"
                                   if blocked else None),
                    })
                    if blocked and fail_fast:
                        break
                except (IdentityError, OSError, ValueError, renderer.RenderError, SafetyError) as error:
                    failures += 1
                    plan["files"].append({"source": str(source), "status": "blocked",
                                          "reason": str(error)[:500]})
                    if fail_fast:
                        break
            plan.update({"status": "blocked" if failures else "ready",
                         "blocked_files": failures})
            encoded = json.dumps(plan, sort_keys=True, ensure_ascii=False).encode("utf-8")
            if len(encoded) > DRY_RUN_PLAN_MAX_BYTES:
                raise SafetyError("dry-run plan exceeds its bounded report size")
            _write_json(state_root / "dry-run-plan.json", plan)
            return 1 if failures else 0
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def launch_supervisor_service(arguments: list[str]) -> int:
    resource = _resource_service()
    _require_safe_preflight(resource)
    from lib.resource_policy import ServiceLimits
    batch_resources = _worker_resource_limits(stage="file", frozen_cap=False)
    owner = f"{os.getuid()}-{uuid.uuid4().hex[:12]}"
    command = [sys.executable, str(Path(__file__).resolve()), "--inside-service", "--owner", owner, *arguments]
    allow = ("HOME", "PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "XDG_STATE_HOME",
             "PDF_STATE_ROOT", "PDF_OUTPUT_DIR", "PDF_CONVERT_INVOCATION_CWD", "PDF_MODEL",
             "PDF_FALLBACK", "PDF_TIMEOUT", "PDF_SOFT_QA_POLICY", "PDF_EXPORT_V2",
             "PDF_AGGREGATE_MEMORY_MAX")
    service_env = {key: os.environ[key] for key in allow if key in os.environ}
    service_env["PDF_AGGREGATE_MEMORY_MAX"] = str(batch_resources.aggregate_memory_max)
    launch_started = time.time()
    result = resource.launch_supervisor_service(
        command=command, owner=owner,
        limits=ServiceLimits(512 * 1024**2, 1024**3, 0, 64, 72 * 60 * 60),
        env=service_env,
        aggregate_memory_max=batch_resources.aggregate_memory_max,
    )
    if "--dry-run" in arguments:
        try:
            state_root, _ = resolve_roots(
                Path(os.environ.get("PDF_CONVERT_INVOCATION_CWD", Path.cwd()))
            )
            plan_path = state_root / "dry-run-plan.json"
            if (plan_path.is_symlink() or not plan_path.is_file()
                    or plan_path.stat().st_size > DRY_RUN_PLAN_MAX_BYTES
                    or plan_path.stat().st_mtime < launch_started - 1):
                raise SafetyError("dry-run service did not produce a fresh bounded plan")
            plan = _read_json_object(plan_path, "dry-run plan", max_bytes=DRY_RUN_PLAN_MAX_BYTES)
            if not isinstance(plan, dict) or plan.get("version") != 1 or plan.get("mode") != "dry-run":
                raise SafetyError("dry-run plan contract is invalid")
            print(json.dumps(plan, sort_keys=True, ensure_ascii=False, indent=2))
            return 0 if BatchSupervisor._service_success(result) else 1
        except (OSError, ValueError, json.JSONDecodeError, SafetyError) as error:
            print(f"pdf-convert: {error}", file=sys.stderr)
            return 1
    if BatchSupervisor._service_success(result):
        return 0
    printed = False
    failure_classification: str | None = None
    try:
        state_root, _ = resolve_roots(Path(os.environ.get("PDF_CONVERT_INVOCATION_CWD", Path.cwd())))
        latest_failure: Path | None = None
        latest_mtime = -1
        for pattern in ("*/failure.json", "*/checkpoint.json"):
            for candidate in (state_root / "jobs").glob(pattern):
                if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > 1 * 1024 * 1024:
                    continue
                modified = candidate.stat().st_mtime_ns
                if candidate.stat().st_mtime >= launch_started - 1 and modified > latest_mtime:
                    latest_failure, latest_mtime = candidate, modified
        if latest_failure is not None:
            record = _read_json_object(latest_failure, "latest worker failure")
            failure_classification = record.get("classification")
            reason = record.get("reason")
            if reason:
                print(f"pdf-convert: {reason}", file=sys.stderr)
                printed = True
    except (OSError, ValueError, json.JSONDecodeError, SafetyError):
        pass
    if not printed:
        summary = BatchSupervisor._result_summary(result)
        print(f"pdf-convert: supervisor failed: {summary}", file=sys.stderr)
    return 1


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safely supervise sequential PDF conversion")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--file", type=Path)
    mode.add_argument("--folder", type=Path)
    mode.add_argument("--prune", action="store_true")
    parser.add_argument("--worker-command", nargs="+", help="Phase 3 supervised worker command")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--older-than", type=int, default=7 * 24 * 60 * 60)
    parser.add_argument("--max-bytes", type=int, default=20 * 1024**3)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--launch", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inside-service", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--owner", help=argparse.SUPPRESS)
    parser.add_argument("--preflight", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if args.prune:
        forward = ["--prune", "--older-than", str(args.older_than), "--max-bytes", str(args.max_bytes)]
        if args.dry_run:
            forward.append("--dry-run")
        if args.yes:
            forward.append("--yes")
    else:
        forward = ["--file", str(args.file)] if args.file else ["--folder", str(args.folder)]
        if args.dry_run:
            forward.append("--dry-run")
    if args.worker_command:
        forward.extend(["--worker-command", *args.worker_command])
    if args.fail_fast:
        forward.append("--fail-fast")
    if args.preflight:
        _require_safe_preflight(_resource_service())
        return 0
    if args.launch:
        if args.inside_service:
            raise SafetyError("supervisor launch cannot be nested")
        return launch_supervisor_service(forward)
    if not args.inside_service:
        raise SafetyError("refusing direct supervisor execution; use --launch")
    if not args.owner:
        raise SafetyError("inside-service execution requires an owner identity")
    resource = _resource_service()
    expected_unit = f"pdfc-{args.owner}-supervisor.service"
    try:
        resource.assert_current_service(expected_unit, maximum_memory=1024**3)
    except (OSError, RuntimeError, ValueError) as error:
        raise SafetyError(f"supervisor service attestation failed: {error}") from error
    runtime_root = _require_private_runtime()
    state_root, output_root = resolve_roots(Path(os.environ.get("PDF_CONVERT_INVOCATION_CWD", Path.cwd())))
    if args.prune:
        _require_safe_preflight(resource)
        report = prune_state(runtime_root, state_root, older_than=args.older_than,
                             max_bytes=args.max_bytes, dry_run=args.dry_run, confirmed=args.yes)
        print(json.dumps(report, sort_keys=True))
        return 0
    worker_command = args.worker_command or ["__SAFE_DEFAULT__"]
    worker_resources = _worker_resource_limits(frozen_cap=True)
    if args.dry_run:
        if args.worker_command:
            raise SafetyError("dry-run planning is available only for the safe PDF worker")
        sources = (Path(os.path.abspath(args.file)),) if args.file else enumerate_pdfs(args.folder)
        return _dry_run_plan(runtime_root, state_root, sources, resource, worker_resources.worker,
                             worker_resources.aggregate_memory_max, fail_fast=args.fail_fast)
    invocation_mode = "file" if args.file else "folder"
    invocation_target = Path(os.path.abspath(args.file or args.folder))
    return BatchSupervisor(runtime_root, state_root, output_root, resource,
                           worker_limits=worker_resources.worker, owner=args.owner,
                           aggregate_memory_max=worker_resources.aggregate_memory_max).run(
        None, worker_command, args.fail_fast, invocation_mode=invocation_mode,
        invocation_target=invocation_target)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("pdf-convert supervisor: interrupted; active services were stopped", file=sys.stderr)
        raise SystemExit(130)
    except Exception as error:
        print(f"pdf-convert supervisor: {error}", file=sys.stderr)
        raise SystemExit(2)

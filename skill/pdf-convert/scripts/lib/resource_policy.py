"""Pure, fail-closed resource contracts for supervised PDF processing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from typing import Iterable

MIB = 1024**2
GIB = 1024**3
HOST_AVAILABLE_RESERVE = 2 * GIB
HOST_RESERVE_FLOOR = 6 * GIB
SUPERVISOR_MAX = GIB
SUPERVISOR_HIGH = 512 * MIB
GUARD_BAND = 256 * MIB
MIN_WORKER_MEMORY = 4 * GIB
CONTEXT_PROMPT_MAX = 64 * 1024
CONTEXT_PNG_MAX = 32 * MIB
CONTEXT_OUTPUT_MAX = 32 * MIB
CONTEXT_VISUAL_TOKENS_MAX = 64_000
@dataclass(frozen=True)
class ServiceLimits:
    memory_high: int
    memory_max: int
    memory_swap_max: int
    tasks_max: int
    runtime_max_sec: int
@dataclass(frozen=True)
class CgroupAncestor:
    memory_max: int | None
    memory_current: int
    reserve_bytes: int = GUARD_BAND
@dataclass(frozen=True)
class ResourceLimits:
    safe: bool
    reason: str | None
    aggregate_memory_max: int | None
    supervisor: ServiceLimits | None
    worker: ServiceLimits | None
@dataclass(frozen=True)
class CgroupMetrics:
    memory_current: int
    memory_peak: int | None
    memory_max: int | None
    swap_current: int
    swap_max: int | None
    swap_peak: int | None
    oom_events: int
    oom_kill_events: int
@dataclass(frozen=True)
class BudgetCheck:
    safe: bool
    reason: str | None
    required_bytes: int = 0
    remaining_launches: int | None = None
def _unsafe(reason: str) -> ResourceLimits:
    return ResourceLimits(False, reason, None, None, None)
def _stage_limits(memory_max: int, stage: str) -> ServiceLimits:
    if stage in {"vision", "file"}:
        runtime = 6 * 60 * 60 if stage == "file" else 3 * 60 * 60
        return ServiceLimits(memory_max * 80 // 100, memory_max, 0, 128, runtime)
    if stage in {"prepare", "render", "qa", "merge"}:
        return ServiceLimits(memory_max * 80 // 100, memory_max, 0, 64, 30 * 60)
    raise ValueError(f"unknown resource stage: {stage}")
def compute_resource_limits(
    *,
    mem_total: int,
    mem_available: int,
    user_cap: int | None = None,
    frozen_cap: bool = False,
    ancestors: Iterable[CgroupAncestor] = (),
    stage: str = "vision",
    cgroup_v2_available: bool = True,
    memory_controller_available: bool = True,
    swap_controller_available: bool = True,
) -> ResourceLimits:
    """Derive service limits or refuse before any uncapped command can start."""
    if not cgroup_v2_available:
        return _unsafe("cgroup v2 accounting is unavailable")
    if not memory_controller_available:
        return _unsafe("the cgroup memory controller is unavailable")
    if not swap_controller_available:
        return _unsafe("the cgroup swap controller is unavailable")
    if mem_total <= 0 or mem_available < 0:
        return _unsafe("invalid host memory evidence")
    if user_cap is not None and user_cap <= 0:
        return _unsafe("user memory cap must be positive")
    host_reserve = max(HOST_RESERVE_FLOOR, mem_total // 4)
    if user_cap is not None and frozen_cap:
        # A supervisor passes this value to every child as a frozen aggregate
        # cap. Keep that aggregate stable, but refuse each new stage when its
        # required worker cap no longer fits current host or ancestor headroom.
        worker_required = user_cap - SUPERVISOR_MAX - GUARD_BAND
        if (mem_available < HOST_AVAILABLE_RESERVE + MIN_WORKER_MEMORY
                or worker_required < MIN_WORKER_MEMORY
                or worker_required > mem_available - HOST_AVAILABLE_RESERVE):
            return _unsafe("current host available memory is below the safe launch reserve")
        candidates = [user_cap]
        for ancestor in ancestors:
            if ancestor.memory_current < 0 or ancestor.reserve_bytes < 0:
                return _unsafe("invalid finite ancestor memory evidence")
            if ancestor.memory_max is not None and ancestor.memory_max < user_cap:
                return _unsafe("frozen aggregate cap exceeds an ancestor memory limit")
            if (ancestor.memory_max is not None
                    and ancestor.memory_max - ancestor.memory_current - ancestor.reserve_bytes
                    < worker_required):
                return _unsafe("ancestor cgroup headroom is below the frozen worker cap")
    else:
        candidates = [mem_total - host_reserve, mem_available - HOST_AVAILABLE_RESERVE]
        if user_cap is not None:
            candidates.append(user_cap)
        for ancestor in ancestors:
            if ancestor.memory_current < 0 or ancestor.reserve_bytes < 0:
                return _unsafe("invalid finite ancestor memory evidence")
            if ancestor.memory_max is not None:
                candidates.append(ancestor.memory_max - ancestor.memory_current - ancestor.reserve_bytes)

    aggregate = min(candidates)
    minimum = SUPERVISOR_MAX + GUARD_BAND + MIN_WORKER_MEMORY
    if aggregate < minimum:
        return _unsafe("insufficient cgroup headroom for supervisor, guard band, and worker")
    worker_max = aggregate - SUPERVISOR_MAX - GUARD_BAND
    supervisor = ServiceLimits(SUPERVISOR_HIGH, SUPERVISOR_MAX, 0, 64, 72 * 60 * 60)
    return ResourceLimits(True, None, aggregate, supervisor, _stage_limits(worker_max, stage))
def estimate_context_budget(
    *, prompt_utf8_bytes: int, png_bytes: int, model_output_bytes: int, visual_tokens: int | None = None
) -> BudgetCheck:
    checks = (
        (prompt_utf8_bytes, CONTEXT_PROMPT_MAX, "prompt exceeds 64 KiB"),
        (png_bytes, CONTEXT_PNG_MAX, "slice PNG bytes exceed 32 MiB"),
        (model_output_bytes, CONTEXT_OUTPUT_MAX, "slice output exceeds 32 MiB"),
    )
    for value, limit, reason in checks:
        if value < 0 or value > limit:
            return BudgetCheck(False, reason)
    if visual_tokens is not None and (visual_tokens < 0 or visual_tokens > CONTEXT_VISUAL_TOKENS_MAX):
        return BudgetCheck(False, "visual context estimate exceeds 64,000 tokens")
    return BudgetCheck(True, None)
def project_disk_budget(
    *, free_bytes: int, source_snapshot: int, active_slice: int, remaining_page_cap: int,
    merge_temp: int, final_output_cap: int, provenance_state: int, retained_quota: int,
    recovery_reserve: int,
) -> BudgetCheck:
    values = (source_snapshot, active_slice, remaining_page_cap, merge_temp, final_output_cap,
              provenance_state, retained_quota, recovery_reserve)
    if free_bytes < 0 or any(value < 0 for value in values):
        return BudgetCheck(False, "invalid disk budget evidence")
    required = sum(values)
    if free_bytes < required:
        return BudgetCheck(False, "disk reserve would be crossed", required)
    return BudgetCheck(True, None, required)
def reserve_session_launch(*, used: int, limit: int) -> BudgetCheck:
    if used < 0 or limit < 0:
        return BudgetCheck(False, "invalid session launch budget")
    if used >= limit:
        return BudgetCheck(False, "session launch budget exhausted", remaining_launches=0)
    return BudgetCheck(True, None, remaining_launches=limit - used - 1)
def resource_policy_fingerprint(limits: ResourceLimits, *, session_limits: dict[str, int]) -> str:
    """Hash every frozen resource and session limit used to resume a job."""
    payload = {
        "limits": asdict(limits),
        "context": [CONTEXT_PROMPT_MAX, CONTEXT_PNG_MAX, CONTEXT_OUTPUT_MAX, CONTEXT_VISUAL_TOKENS_MAX],
        "session_limits": session_limits,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
def _read_number(path: Path) -> int | None:
    value = path.read_text(encoding="ascii").strip()
    return None if value == "max" else int(value)
def _read_events(path: Path) -> dict[str, int]:
    return {name: int(value) for name, value in (line.split() for line in path.read_text().splitlines())}
def read_cgroup_metrics(cgroup_path: Path) -> CgroupMetrics:
    """Read required cgroup-v2 evidence; missing files are a hard failure."""
    events = _read_events(cgroup_path / "memory.events")
    peak_path = cgroup_path / "memory.swap.peak"
    return CgroupMetrics(
        memory_current=int((cgroup_path / "memory.current").read_text().strip()),
        memory_peak=_read_number(cgroup_path / "memory.peak"),
        memory_max=_read_number(cgroup_path / "memory.max"),
        swap_current=int((cgroup_path / "memory.swap.current").read_text().strip()),
        swap_max=_read_number(cgroup_path / "memory.swap.max"),
        swap_peak=_read_number(peak_path) if peak_path.exists() else None,
        oom_events=events.get("oom", 0),
        oom_kill_events=events.get("oom_kill", 0),
    )
def verify_success_metrics(metrics: CgroupMetrics) -> BudgetCheck:
    if metrics.swap_max != 0 or metrics.swap_current != 0:
        return BudgetCheck(False, "worker cgroup does not prove zero swap")
    if metrics.oom_events or metrics.oom_kill_events:
        return BudgetCheck(False, "worker cgroup reported an OOM event")
    if metrics.memory_max is None or metrics.memory_peak is None:
        return BudgetCheck(False, "worker cgroup lacks finite memory peak evidence")
    if metrics.memory_peak > metrics.memory_max:
        return BudgetCheck(False, "worker memory peak exceeded MemoryMax")
    return BudgetCheck(True, None)

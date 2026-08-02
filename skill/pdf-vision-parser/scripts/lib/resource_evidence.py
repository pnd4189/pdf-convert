"""Bounded per-file resource evidence; never retain one record per page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .atomic_state import read_json, write_json_atomic


MAX_STAGES = 16
MAX_HISTORY_VALUES = 4
REQUIRED_STAGES = ("prepare", "render", "vision", "qa", "merge")


def _value(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def _validate_existing(value: Any) -> dict:
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("resource evidence contract is invalid")
    stages = value.get("stages")
    if not isinstance(stages, dict) or len(stages) > MAX_STAGES:
        raise ValueError("resource evidence stages are invalid")
    for name, record in stages.items():
        if not isinstance(name, str) or not name or len(name) > 64 or not isinstance(record, dict):
            raise ValueError("resource evidence stage record is invalid")
        if type(record.get("runs")) is not int or record["runs"] < 0:
            raise ValueError("resource evidence run count is invalid")
        for key in ("memory_peak_max", "swap_current_max", "oom_events", "oom_kill_events"):
            if type(record.get(key)) is not int or record[key] < 0:
                raise ValueError("resource evidence metric is invalid")
        for key in ("memory_max_values", "swap_max_values"):
            values = record.get(key)
            if not isinstance(values, list) or len(values) > MAX_HISTORY_VALUES:
                raise ValueError("resource evidence history is invalid")
            if any(type(item) is not int or item < 0 for item in values):
                raise ValueError("resource evidence history value is invalid")
        if type(record.get("cgroup_empty")) is not bool or type(record.get("metrics_sampled")) is not bool:
            raise ValueError("resource evidence status is invalid")
    return value


def is_complete(value: Any) -> bool:
    """Return true only for evidence proving every bounded stage was sampled."""
    try:
        value = _validate_existing(value)
    except ValueError:
        return False
    stages = value["stages"]
    for name in REQUIRED_STAGES:
        record = stages.get(name)
        if (not isinstance(record, dict) or record.get("runs", 0) < 1
                or not record.get("cgroup_empty") or not record.get("metrics_sampled")):
            return False
        if not record.get("memory_max_values") or not record.get("swap_max_values"):
            return False
        if (record.get("swap_current_max") != 0
                or any(value != 0 for value in record["swap_max_values"])
                or record.get("memory_peak_max", 0) > max(record["memory_max_values"])
                or record.get("oom_events") or record.get("oom_kill_events")):
            return False
    return True


def record(path: Path, stage: str, result: Any) -> dict:
    """Merge one stage summary into a small atomic ledger."""
    if not isinstance(stage, str) or not stage or len(stage) > 64:
        raise ValueError("resource evidence stage name is invalid")
    if path.is_symlink() or path.exists() and path.stat().st_size > 1 * 1024 * 1024:
        raise ValueError("resource evidence path is unsafe or exceeds its bound")
    if path.is_file():
        existing = _validate_existing(read_json(path, max_bytes=1 * 1024 * 1024))
    else:
        existing = {"version": 1, "stages": {}}
    metrics = _value(result, "metrics", None)
    stage_record = existing["stages"].setdefault(stage, {
        "runs": 0, "cgroup_empty": True, "metrics_sampled": True,
        "memory_peak_max": 0, "memory_max_values": [], "swap_max_values": [],
        "swap_current_max": 0, "oom_events": 0, "oom_kill_events": 0,
    })
    stage_record["runs"] += 1
    stage_record["cgroup_empty"] = bool(stage_record["cgroup_empty"] and _value(result, "cgroup_empty", False))
    sampled = bool(_value(result, "metrics_sampled", False))
    stage_record["metrics_sampled"] = bool(stage_record["metrics_sampled"] and sampled)
    if metrics is not None:
        peak = _value(metrics, "memory_peak", None)
        memory_max = _value(metrics, "memory_max", None)
        swap_max = _value(metrics, "swap_max", None)
        swap_current = _value(metrics, "swap_current", 0) or 0
        if isinstance(peak, int):
            stage_record["memory_peak_max"] = max(stage_record["memory_peak_max"], peak)
        if type(memory_max) is int and memory_max >= 0 and memory_max not in stage_record["memory_max_values"]:
            stage_record["memory_max_values"] = [*stage_record["memory_max_values"], memory_max][-MAX_HISTORY_VALUES:]
        if type(swap_max) is int and swap_max >= 0 and swap_max not in stage_record["swap_max_values"]:
            stage_record["swap_max_values"] = [*stage_record["swap_max_values"], swap_max][-MAX_HISTORY_VALUES:]
        stage_record["swap_current_max"] = max(stage_record["swap_current_max"], swap_current)
        stage_record["oom_events"] = max(stage_record["oom_events"], int(_value(metrics, "oom_events", 0) or 0))
        stage_record["oom_kill_events"] = max(stage_record["oom_kill_events"], int(_value(metrics, "oom_kill_events", 0) or 0))
    write_json_atomic(path, existing)
    return existing


def attach_to_provenance(provenance: Path, evidence: Path) -> None:
    """Add the bounded evidence object to the private provenance sidecar."""
    if (not evidence.is_file() or evidence.is_symlink()
            or evidence.stat().st_size > 1 * 1024 * 1024):
        raise ValueError("resource evidence is missing")
    value = read_json(provenance, max_bytes=1 * 1024 * 1024)
    if not isinstance(value, dict):
        raise ValueError("provenance contract is not an object")
    value["resource_evidence"] = _validate_existing(read_json(evidence, max_bytes=1 * 1024 * 1024))
    write_json_atomic(provenance, value)

"""Crash-safe JSON state and small status-transition contracts."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any


class StateError(ValueError):
    """Raised for malformed, unsafe, or illegal state."""


STATUSES = {"pending", "running", "qa_failed", "complete", "failed", "aborted"}
ALLOWED_TRANSITIONS = {
    "pending": {"running", "failed", "aborted"},
    "running": {"qa_failed", "complete", "failed", "aborted"},
    "qa_failed": {"running", "failed", "aborted"},
    "aborted": {"running", "failed"},
    "complete": set(),
    "failed": set(),
}


def _safe_target(path: Path) -> None:
    if path.is_symlink():
        raise StateError(f"state target must not be a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)


def write_json_atomic(path: str | os.PathLike[str], value: Any) -> None:
    target = Path(path)
    _safe_target(target)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.part")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(temp, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        parent_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def read_json(path: str | os.PathLike[str], *, max_bytes: int = 64 * 1024 * 1024) -> Any:
    target = Path(path)
    if max_bytes <= 0:
        raise StateError("JSON byte bound must be positive")
    if target.is_symlink() or not target.is_file():
        raise StateError(f"state file must not be a symlink: {target}")
    try:
        with target.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise StateError(f"state file exceeds its {max_bytes}-byte bound: {target}")
        return json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"invalid state file: {target}: {exc}") from exc


def transition(current: str, new: str) -> str:
    if current not in STATUSES or new not in STATUSES or new not in ALLOWED_TRANSITIONS[current]:
        raise StateError(f"illegal status transition: {current} -> {new}")
    return new


def write_status(path: str | os.PathLike[str], current: str, new: str, **fields: Any) -> dict:
    transition(current, new)
    record = {"version": 1, "status": new, **fields}
    write_json_atomic(path, record)
    return record


def validate_page_set(page_ids: list[int] | tuple[int, ...], expected: set[int]) -> None:
    actual = list(page_ids)
    if len(actual) != len(set(actual)) or set(actual) != expected:
        raise StateError(f"page set mismatch: expected {sorted(expected)[:5]}..., got {sorted(set(actual))[:5]}...")


def validate_artifact(path: str | os.PathLike[str], *, expected_schema: set[str] | None = None) -> dict:
    value = read_json(path)
    if not isinstance(value, dict) or not isinstance(value.get("metadata"), dict):
        raise StateError("final artifact is not an ADE object")
    schema = value["metadata"].get("schema_version")
    if expected_schema and schema not in expected_schema:
        raise StateError(f"unsupported schema version: {schema}")
    for key in ("top_level", "split_level", "chunk_level", "grounding"):
        if key not in value:
            raise StateError(f"final artifact missing key: {key}")
    return value

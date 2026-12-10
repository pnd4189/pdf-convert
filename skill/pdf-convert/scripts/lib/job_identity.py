"""Small, dependency-free identity and filesystem safety contracts.

The batch supervisor hashes an immutable source snapshot before any render
work.  Every read is no-follow and the source is stat'ed before and after the
copy so a concurrent replacement cannot produce a mixed-generation job.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import unicodedata
from pathlib import Path
from typing import BinaryIO


class IdentityError(ValueError):
    """Raised when a source or state path cannot be trusted."""


def _regular_nosymlink(path: Path) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise IdentityError(f"source is not accessible: {path}: {exc}") from exc
    if not stat_is_regular(st.st_mode) or os.path.islink(path):
        raise IdentityError(f"source must be a regular non-symlink file: {path}")
    return st


def stat_is_regular(mode: int) -> bool:
    return (mode & 0o170000) == 0o100000


def _open_source(path: Path) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise IdentityError(f"cannot open source without following links: {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat_is_regular(st.st_mode):
            raise IdentityError(f"source is not regular: {path}")
        return fd, st
    except Exception:
        os.close(fd)
        raise


def _same_identity(before: os.stat_result, after: os.stat_result) -> bool:
    return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    )


def fingerprint_open_file(stream: BinaryIO, before: os.stat_result, chunk_size: int = 1 << 20) -> dict:
    digest = hashlib.sha256()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        digest.update(chunk)
    return {"sha256": digest.hexdigest(), "bytes": before.st_size}


def source_fingerprint(path: str | os.PathLike[str]) -> dict:
    """Hash a stable source generation and include identity evidence."""
    source = Path(path)
    fd, before = _open_source(source)
    try:
        with os.fdopen(fd, "rb", closefd=True) as stream:
            result = fingerprint_open_file(stream, before)
        fd = -1
        after = os.stat(source, follow_symlinks=False)
    finally:
        if fd >= 0:
            os.close(fd)
    if not _same_identity(before, after):
        raise IdentityError(f"source changed while hashing: {source}")
    result.update({"path": str(source.resolve()), "dev": before.st_dev, "ino": before.st_ino,
                   "mtime_ns": before.st_mtime_ns})
    return result


def create_source_snapshot(source_path: str | os.PathLike[str], snapshot_path: str | os.PathLike[str]) -> dict:
    """Copy a source generation atomically and return its fingerprint."""
    source = Path(source_path)
    destination = Path(snapshot_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, before = _open_source(source)
    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(8)}.part")
    try:
        with os.fdopen(fd, "rb", closefd=True) as src, open(temporary, "xb") as dst:
            digest = hashlib.sha256()
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        fd = -1
        after = os.stat(source, follow_symlinks=False)
        if not _same_identity(before, after):
            raise IdentityError(f"source changed while snapshotting: {source}")
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        dir_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return {"path": str(source.resolve()), "snapshot": str(destination),
                "sha256": digest.hexdigest(), "bytes": before.st_size,
                "dev": before.st_dev, "ino": before.st_ino, "mtime_ns": before.st_mtime_ns}
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def safe_slug(value: str, limit: int = 48) -> str:
    normalized = unicodedata.normalize("NFKD", value.replace("đ", "d").replace("Đ", "D"))
    ascii_value = "".join(c for c in normalized if not unicodedata.combining(c))
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_value).strip("-").lower()
    if not slug:
        return "document"[:limit]
    if len(slug) <= limit:
        return slug
    if limit >= 20:
        tail_len = min(14, max(6, limit // 4))
        head_len = max(1, limit - tail_len - 1)
        head = slug[:head_len].rstrip("-")
        tail = slug[-tail_len:].lstrip("-")
        combined = f"{head}-{tail}".strip("-") if (head and tail) else slug[:limit].strip("-")
        return (combined or "document")[:limit].strip("-") or "document"[:limit]
    return slug[:limit].strip("-") or "document"[:limit]


def make_job_id(source: dict, slug: str, policy_fingerprint: str) -> str:
    seed = f"{source.get('sha256','')}:{source.get('bytes',0)}:{policy_fingerprint}".encode()
    return f"{safe_slug(slug, 30)}-{hashlib.sha256(seed).hexdigest()[:20]}"


def resolve_private_root(raw: str | None, default: Path, *, create: bool = True) -> Path:
    root = Path(raw).expanduser() if raw else default
    if not root.is_absolute():
        raise IdentityError(f"root must be absolute: {root}")
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    st = root.stat()
    if st.st_uid != os.getuid() or not root.is_dir():
        raise IdentityError(f"root is not a private directory owned by the invoking user: {root}")
    if not root.is_dir():
        raise IdentityError(f"root is not a directory: {root}")
    return root


def state_root(explicit: str | None = None) -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    default = Path(xdg) / "pdf-convert" if xdg else Path.home() / ".local" / "state" / "pdf-convert"
    return resolve_private_root(explicit or os.environ.get("PDF_STATE_ROOT"), default)


def runtime_root() -> Path:
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if not raw:
        raise IdentityError("XDG_RUNTIME_DIR is required; refusing shared /tmp fallback")
    root = Path(raw)
    if not root.is_dir() or root.stat().st_uid != os.getuid() or (root.stat().st_mode & 0o077):
        raise IdentityError(f"XDG_RUNTIME_DIR must be a private user-owned directory: {root}")
    child = root / "pdf-convert"
    child.mkdir(mode=0o700, exist_ok=True)
    os.chmod(child, 0o700)
    return child

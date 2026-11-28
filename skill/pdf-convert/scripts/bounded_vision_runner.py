#!/usr/bin/env python3
"""Run one agy process while enforcing writable-directory byte/file caps."""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path


class OutputLimitError(RuntimeError):
    """The model crossed a bounded writable-output contract."""


_PR_GET_CHILD_SUBREAPER = 37
_PR_SET_CHILD_SUBREAPER = 36
_PROC_SCAN_LIMIT = 4096
_DESCENDANT_DRAIN_SECONDS = 2.0


def _proc_record(pid: int) -> tuple[int, int, int] | None:
    """Return pid, parent pid, and start time from one /proc stat record."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except (FileNotFoundError, PermissionError, OSError):
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2:].split()
    if len(fields) < 20:
        return None
    try:
        return pid, int(fields[1]), int(fields[19])
    except ValueError:
        return None


def _proc_snapshot() -> dict[int, tuple[int, int, int]]:
    """Read a bounded process table for child-reaper cleanup."""
    records: dict[int, tuple[int, int, int]] = {}
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                record = _proc_record(int(entry.name))
                if record is not None:
                    records[record[0]] = record
                    if len(records) > _PROC_SCAN_LIMIT:
                        raise OutputLimitError("process table exceeds the bounded cleanup limit")
    except FileNotFoundError:
        return records
    return records


def _descendants(snapshot: dict[int, tuple[int, int, int]], roots: tuple[int, ...],
                 baseline: set[tuple[int, int]]) -> dict[int, tuple[int, int, int]]:
    children: dict[int, list[tuple[int, int, int]]] = {}
    for record in snapshot.values():
        children.setdefault(record[1], []).append(record)
    found: dict[int, tuple[int, int, int]] = {}
    pending = list(roots)
    while pending:
        parent = pending.pop()
        for record in children.get(parent, ()):
            identity = (record[0], record[2])
            if identity in baseline or record[0] == os.getpid() or record[0] in found:
                continue
            found[record[0]] = record
            pending.append(record[0])
    return found


def _enable_child_subreaper() -> tuple[object, int]:
    """Make orphaned agy descendants observable and reapable by this runner."""
    if not sys.platform.startswith("linux"):
        raise OutputLimitError("bounded descendant reaping requires Linux child subreaper support")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        previous = ctypes.c_int()
        if prctl(_PR_GET_CHILD_SUBREAPER, ctypes.byref(previous), 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_GET_CHILD_SUBREAPER failed")
        if prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER failed")
        return libc, previous.value
    except (AttributeError, OSError) as error:
        raise OutputLimitError(f"cannot establish bounded child reaper: {error}") from error


def _restore_child_subreaper(state: tuple[object, int]) -> None:
    libc, previous = state
    try:
        if libc.prctl(_PR_SET_CHILD_SUBREAPER, previous, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER restore failed")
    except (AttributeError, OSError) as error:
        raise OutputLimitError(f"cannot restore child reaper state: {error}") from error


def _reap_without_blocking(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, ProcessLookupError):
        pass


def _drain_descendants(process_pid: int, process_start_time: int,
                       baseline: set[tuple[int, int]],
                       *, force: bool = True) -> bool:
    """Kill and reap descendants that survive the agy parent."""
    violation = False
    deadline = time.monotonic() + _DESCENDANT_DRAIN_SECONDS
    hard_deadline = deadline + _DESCENDANT_DRAIN_SECONDS
    while True:
        snapshot = _proc_snapshot()
        current_process = snapshot.get(process_pid)
        if current_process is not None and current_process[2] != process_start_time:
            raise OutputLimitError("agy process identity changed before descendant cleanup")
        roots = (os.getpid(), process_pid) if process_pid != os.getpid() else (os.getpid(),)
        targets = _descendants(snapshot, roots, baseline)
        if not targets:
            return violation
        violation = True
        current_signal = signal.SIGTERM if force and time.monotonic() < deadline else signal.SIGKILL
        for pid in targets:
            try:
                os.kill(pid, current_signal)
            except ProcessLookupError:
                pass
            _reap_without_blocking(pid)
        if time.monotonic() >= hard_deadline:
            raise OutputLimitError("agy descendant processes could not be reaped")
        time.sleep(0.05)


def inspect_outputs(md_dir: Path, log_file: Path, *, max_files: int,
                    max_md_bytes: int, max_page_bytes: int, max_log_bytes: int,
                    state_dir: Path | None = None, max_state_entries: int = 256,
                    max_state_bytes: int = 64 * 1024 * 1024) -> None:
    if min(max_files, max_md_bytes, max_page_bytes, max_log_bytes) <= 0:
        raise OutputLimitError("all writable-output caps must be positive")
    if md_dir.is_symlink() or not md_dir.is_dir():
        raise OutputLimitError("agy markdown directory is symlinked or not a directory")
    log_info = log_file.lstat()
    if not stat.S_ISREG(log_info.st_mode) or log_info.st_size > max_log_bytes:
        raise OutputLimitError("agy log is not regular or crossed its byte cap")
    file_count = 0
    markdown_bytes = 0
    with os.scandir(md_dir) as entries:
        for entry in entries:
            file_count += 1
            if file_count > max_files:
                raise OutputLimitError("agy crossed the writable entry-count cap")
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                raise OutputLimitError("agy created a directory, symlink, or non-regular output")
            info = entry.stat(follow_symlinks=False)
            markdown_bytes += info.st_size
            if info.st_size > max_page_bytes:
                raise OutputLimitError("agy crossed the per-page byte cap")
            if markdown_bytes > max_md_bytes:
                raise OutputLimitError("agy crossed the slice output byte cap")
    if state_dir is None:
        return
    if (state_dir.is_symlink() or not state_dir.is_dir()
            or max_state_entries <= 0 or max_state_bytes <= 0):
        raise OutputLimitError("invalid agy state quota or directory")
    pending = [state_dir]
    state_entries = 0
    state_bytes = 0
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                state_entries += 1
                if state_entries > max_state_entries:
                    raise OutputLimitError("agy state crossed the entry-count cap")
                if entry.is_symlink():
                    raise OutputLimitError("agy state contains a symlink")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise OutputLimitError("agy state contains a non-regular entry")
                state_bytes += entry.stat(follow_symlinks=False).st_size
                if state_bytes > max_state_bytes:
                    raise OutputLimitError("agy state crossed the byte cap")


def terminate_group(process: subprocess.Popen[bytes], *, process_start_time: int | None = None,
                    process_group_id: int | None = None) -> None:
    """Terminate the parent and every descendant in its private process group."""
    if process_group_id is None:
        process_group_id = process.pid
    if process_start_time is not None:
        current = _proc_record(process.pid)
        if current is not None and current[2] != process_start_time:
            return
    try:
        os.killpg(process_group_id, signal.SIGTERM)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process_group_id, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=2)


def run(command: list[str], md_dir: Path, log_file: Path, *, max_files: int,
        max_md_bytes: int, max_page_bytes: int, max_log_bytes: int,
        prompt_file: Path | None = None, state_dir: Path | None = None,
        max_state_entries: int = 256, max_state_bytes: int = 64 * 1024 * 1024) -> int:
    if not command or not md_dir.is_dir() or md_dir.is_symlink() or log_file.is_symlink():
        raise OutputLimitError("invalid bounded vision runner paths or command")
    inspect_outputs(md_dir, log_file, max_files=max_files, max_md_bytes=max_md_bytes,
                    max_page_bytes=max_page_bytes, max_log_bytes=max_log_bytes,
                    state_dir=state_dir, max_state_entries=max_state_entries,
                    max_state_bytes=max_state_bytes)
    if prompt_file is not None:
        info = prompt_file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
            raise OutputLimitError("slice prompt is not regular or crossed its byte cap")
        with prompt_file.open("rb") as stream:
            raw_prompt = stream.read(64 * 1024 + 1)
        if len(raw_prompt) > 64 * 1024:
            raise OutputLimitError("slice prompt crossed its byte cap while reading")
        try:
            prompt = raw_prompt.decode("utf-8")
        except UnicodeDecodeError as error:
            raise OutputLimitError(f"slice prompt is not valid UTF-8: {error}") from error
        if command.count("__PDF_SLICE_PROMPT__") != 1:
            raise OutputLimitError("agy command does not contain one prompt placeholder")
        command = [prompt if item == "__PDF_SLICE_PROMPT__" else item for item in command]
    baseline_snapshot = _proc_snapshot()
    baseline = {(record[0], record[2]) for record in
                _descendants(baseline_snapshot, (os.getpid(),), set())}
    reaper_state = _enable_child_subreaper()
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except BaseException:
        _restore_child_subreaper(reaper_state)
        raise
    process_record = _proc_record(process.pid)
    if process_record is None:
        try:
            terminate_group(process)
        finally:
            _restore_child_subreaper(reaper_state)
        raise OutputLimitError("cannot attest the agy process identity")
    process_start_time = process_record[2]
    try:
        process_group_id = os.getpgid(process.pid)
    except ProcessLookupError:
        try:
            terminate_group(process, process_start_time=process_start_time)
        finally:
            _restore_child_subreaper(reaper_state)
        raise OutputLimitError("cannot attest the agy process group")
    drain_done = False

    def drain_once() -> bool:
        nonlocal drain_done
        if drain_done:
            return False
        drain_done = True
        return _drain_descendants(process.pid, process_start_time, baseline)

    def stop(_signum: int, _frame: object) -> None:
        terminate_group(process, process_start_time=process_start_time,
                        process_group_id=process_group_id)
        drain_once()
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while process.poll() is None:
            inspect_outputs(md_dir, log_file, max_files=max_files, max_md_bytes=max_md_bytes,
                            max_page_bytes=max_page_bytes, max_log_bytes=max_log_bytes,
                            state_dir=state_dir, max_state_entries=max_state_entries,
                            max_state_bytes=max_state_bytes)
            time.sleep(0.1)
        inspect_outputs(md_dir, log_file, max_files=max_files, max_md_bytes=max_md_bytes,
                        max_page_bytes=max_page_bytes, max_log_bytes=max_log_bytes,
                        state_dir=state_dir, max_state_entries=max_state_entries,
                        max_state_bytes=max_state_bytes)
        return_code = int(process.returncode or 0)
        if drain_once():
            raise OutputLimitError("agy exited while descendant processes were still alive")
        return return_code
    except (OSError, OutputLimitError, subprocess.SubprocessError):
        terminate_group(process, process_start_time=process_start_time,
                        process_group_id=process_group_id)
        drain_once()
        raise
    finally:
        # A filesystem race can raise before the output cap is classified.  The
        # watchdog must never return while a detached agy descendant survives.
        if process.poll() is None:
            terminate_group(process, process_start_time=process_start_time,
                            process_group_id=process_group_id)
        else:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                terminate_group(process, process_start_time=process_start_time,
                                process_group_id=process_group_id)
        try:
            drain_once()
        finally:
            _restore_child_subreaper(reaper_state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bounded agy output watchdog")
    parser.add_argument("--md-dir", required=True, type=Path)
    parser.add_argument("--log-file", required=True, type=Path)
    parser.add_argument("--max-files", required=True, type=int)
    parser.add_argument("--max-md-bytes", required=True, type=int)
    parser.add_argument("--max-page-bytes", required=True, type=int)
    parser.add_argument("--max-log-bytes", required=True, type=int)
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--max-state-entries", type=int, default=256)
    parser.add_argument("--max-state-bytes", type=int, default=64 * 1024 * 1024)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        return run(command, args.md_dir, args.log_file, max_files=args.max_files,
                   max_md_bytes=args.max_md_bytes, max_page_bytes=args.max_page_bytes,
                   max_log_bytes=args.max_log_bytes, prompt_file=args.prompt_file,
                   state_dir=args.state_dir, max_state_entries=args.max_state_entries,
                   max_state_bytes=args.max_state_bytes)
    except (OSError, OutputLimitError, subprocess.SubprocessError) as error:
        print(f"bounded vision runner: {error}", file=sys.stderr)
        return 90


if __name__ == "__main__":
    raise SystemExit(main())

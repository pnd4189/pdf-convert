#!/usr/bin/env python3
"""Auto-Yield resource guard for machines that share local OCR with video rendering.

Ensures PDF local OCR / batch processing NEVER competes with video rendering
(ffmpeg, hyperframes, remotion, headless Chromium, ~/animation/.film.lock) or
heavy foreground CPU load. When video render is detected, terminates this skill's own
llama-server immediately (0 MB RAM, 0% CPU) and enforces a post-render cooldown.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable

HOME = Path.home()
PAUSE_FOR_RENDER_FILE = Path(os.environ.get("PDF_PAUSE_FOR_RENDER_FILE", str(HOME / ".local/state/pdf-convert/PAUSE_FOR_RENDER")))
FILM_LOCK_FILE = HOME / "animation" / ".film.lock"
LAST_RENDER_MARKER = Path(os.environ.get("PDF_LAST_RENDER_MARKER", str(HOME / ".local/state/pdf-convert/.last_render_active")))

RENDER_EXACT_COMMS = {"ffmpeg", "hyperframes", "remotion"}
CHROMIUM_COMMS = {"chromium", "chromium-browser", "chrome", "headless_shell"}
CHROMIUM_RENDER_HINTS = ("hyperframes", "remotion", "animation")
LOCAL_OCR_ROOT = Path(os.environ.get("PDF_LOCAL_OCR_ROOT", str(HOME / ".local/share/pdf-local-ocr"))).expanduser()

# %CPU limits per core, so a busy desktop with many cores is not mistaken for a render.
_CORES = os.cpu_count() or 4
BUSY_CPU_PCT = 65.0 * _CORES
COOLDOWN_CPU_PCT = 30.0 * _CORES


def _cooldown_sec() -> int:
    try:
        return max(0, int(os.environ.get("PDF_RENDER_COOLDOWN_SEC", "180")))
    except ValueError:
        return 180


def _film_lock_path() -> Path:
    custom = os.environ.get("PDF_FILM_LOCK_PATH")
    return Path(custom) if custom else FILM_LOCK_FILE


def own_llama_server_pids() -> list[int]:
    """PIDs of llama-server processes started from this skill's runtime folder, never anyone else's."""
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,comm,args"], text=True, timeout=5)
    except Exception:
        return []
    pids: list[int] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[1] == "llama-server" and f"{LOCAL_OCR_ROOT}/" in parts[2]:
            pids.append(int(parts[0]))
    return pids


def stop_own_llama_server() -> None:
    """Stop a llama-server left behind by an earlier run of this skill."""
    for pid in own_llama_server_pids():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def non_ocr_cpu_pct(ignore_pids: set[int] | None = None) -> float:
    """Sum live %CPU across non-OCR processes (avoids 1-minute loadavg lag after llama-server exits)."""
    ignore = set(ignore_pids or set())
    ignore.add(os.getpid())
    total = 0.0
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,comm,pcpu"], text=True, timeout=5)
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
                pcpu = float(parts[2])
            except ValueError:
                continue
            if pid in ignore:
                continue
            comm = parts[1].strip().lower()
            if comm == "llama-server":
                continue
            total += pcpu
    except Exception:
        return 0.0
    return total


def detect_active_video_render(ignore_pids: set[int] | None = None) -> tuple[bool, str]:
    """Return (True, reason) if a video rendering job or heavy CPU contention is active."""
    ignore = ignore_pids or set()

    if os.environ.get("PDF_FORCE_RENDER_ACTIVE") == "1":
        return True, "PDF_FORCE_RENDER_ACTIVE=1"

    if PAUSE_FOR_RENDER_FILE.exists():
        return True, f"manual marker present ({PAUSE_FOR_RENDER_FILE})"

    lock_path = _film_lock_path()
    if lock_path.exists():
        try:
            with open(lock_path, "r", encoding="utf-8") as fd:
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    return True, f"flock held on {lock_path}"
        except OSError:
            pass

    try:
        out = subprocess.check_output(["ps", "-eo", "pid,comm,args"], text=True, timeout=5)
        for line in out.splitlines()[1:]:
            parts = line.strip().split(None, 2)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid in ignore:
                continue
            comm = parts[1].strip().lower()
            args = parts[2].lower() if len(parts) >= 3 else ""
            if comm in RENDER_EXACT_COMMS:
                return True, f"video render process active ({comm}, pid={pid})"
            if any(c in comm for c in CHROMIUM_COMMS) and any(h in args for h in CHROMIUM_RENDER_HINTS):
                return True, f"headless browser render active ({comm}, pid={pid})"
            if ("hyperframes" in args or "remotion" in args) and comm in {"node", "bun", "python3"}:
                if "render_guard" not in args and "verify_hybrid_e2e" not in args:
                    return True, f"video render runner active ({comm}, pid={pid})"
            if any(h in args for h in ("/film/", "quizvn/render", "tts_lines.py")) and "render_guard" not in args:
                return True, f"film/TTS render pipeline active ({comm}, pid={pid})"
    except Exception:
        pass

    other_cpu = non_ocr_cpu_pct(ignore_pids=ignore)
    if other_cpu >= BUSY_CPU_PCT:
        return True, f"high non-OCR CPU usage={other_cpu:.1f}% (threshold {BUSY_CPU_PCT:.1f}%)"

    return False, ""


def _record_render_active(ts: float) -> None:
    try:
        LAST_RENDER_MARKER.parent.mkdir(parents=True, exist_ok=True)
        LAST_RENDER_MARKER.write_text(f"{ts:.3f}\n", encoding="utf-8")
    except OSError:
        pass


def _read_last_render_ts() -> float | None:
    if not LAST_RENDER_MARKER.exists():
        return None
    try:
        return float(LAST_RENDER_MARKER.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def clear_cooldown_marker() -> None:
    try:
        LAST_RENDER_MARKER.unlink(missing_ok=True)
    except OSError:
        pass


def should_yield(
    stop_llama_cb: Callable[[], None] | None = None,
    ignore_pids: set[int] | None = None,
) -> tuple[bool, str]:
    """Check active video render or post-render cooldown; unload llama-server if yielding."""
    active, reason = detect_active_video_render(ignore_pids=ignore_pids)
    now = time.time()
    if active:
        _record_render_active(now)
        if stop_llama_cb is not None:
            try:
                stop_llama_cb()
            except Exception:
                pass
        stop_own_llama_server()
        return True, f"active render ({reason})"

    last_ts = _read_last_render_ts()
    cooldown = _cooldown_sec()
    if last_ts is not None and cooldown > 0:
        elapsed = now - last_ts
        if elapsed < cooldown:
            if stop_llama_cb is not None:
                try:
                    stop_llama_cb()
                except Exception:
                    pass
            stop_own_llama_server()
            return True, f"post-render cooldown ({cooldown - elapsed:.0f}s remaining)"
        if elapsed < cooldown * 2:
            other_cpu = non_ocr_cpu_pct(ignore_pids=ignore_pids)
            if other_cpu > COOLDOWN_CPU_PCT:
                if stop_llama_cb is not None:
                    try:
                        stop_llama_cb()
                    except Exception:
                        pass
                stop_own_llama_server()
                return True, f"post-render non-OCR CPU still elevated ({other_cpu:.1f}% > {COOLDOWN_CPU_PCT:.1f}%)"

    return False, ""


if __name__ == "__main__":
    y, msg = should_yield()
    print(f"yield={y} reason={msg or 'idle'}")

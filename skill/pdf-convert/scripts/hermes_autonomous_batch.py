#!/usr/bin/env python3
"""Reusable zero-supervisor autonomous batch runner for Hermes `no-agent` cron.

Designed to orchestrate ANY Google Drive (rclone) or local PDF folder conversion
using `/pdf-convert` v4.2's native 3-tier hybrid routing (`Tier 0 PyMuPDF` +
`Tier 1 Local Dual-Xiaomi Q8_0` + `Tier 2 agy -p Gemini Neon`).

Google Antigravity Terms §6 Compliance (strict):
  - Every interaction with `agy` / Gemini strictly invokes the unmodified `agy` CLI
    in official headless mode with flags BEFORE `-p`:
      `agy --model <model> --print-timeout <t> [flags] -p "/pdf-convert ..."`
  - NEVER reads or reuses `agy` OAuth tokens, NEVER modifies/bypasses `agy` runtime,
    and NEVER hosts `agy` as a raw model/provider backend for Hermes or another bot.
  - Local Tier 0 (PyMuPDF) and Tier 1 (`llama.cpp` GGUF) run offline via pure Python
    (`agy_batch_cli.py local-pass`), consuming 0.00% Gemini quota. Only when
    `remaining_neon_pages > 0` does this worker hand the bounded `/pdf-convert` task
    to `agy ... -p "/pdf-convert ..."`.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SKILL_SCRIPTS = Path(__file__).resolve().parent
AGY_BATCH_CLI = SKILL_SCRIPTS / "agy_batch_cli.py"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"

RCLONE_RATE_FLAGS = [
    "--retries", "10",
    "--low-level-retries", "30",
    "--tpslimit", "2",
    "--drive-pacer-min-sleep", "200ms",
]


def build_agy_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}
    env["HOME"] = str(Path.home())
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    local_bin = str(Path.home() / ".local" / "bin")
    path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    if local_bin not in path.split(":"):
        env["PATH"] = f"{local_bin}:{path}"
    return env


def check_gemini_quota_ok(env: dict[str, str], min_pct: float = 5.0) -> tuple[bool, dict[str, Any]]:
    """Parse `agy usage` without touching token files."""
    info: dict[str, Any] = {"five_hour_pct": None, "weekly_pct": None}
    try:
        proc = subprocess.run(["agy", "usage"], capture_output=True, text=True, timeout=60, env=env)
        raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in raw.splitlines():
            if "Gemini Models" not in line:
                continue
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
            if not m:
                continue
            val = float(m.group(1))
            if "Five Hour" in line:
                info["five_hour_pct"] = val
            elif "Weekly" in line:
                info["weekly_pct"] = val
    except Exception:
        return False, info
    ok = (
        (info["five_hour_pct"] is None or info["five_hour_pct"] >= min_pct)
        and (info["weekly_pct"] is None or info["weekly_pct"] >= min_pct)
    )
    return ok, info


def run_local_pass_cli(
    pdf_path: Path,
    output_dir: Path,
    state_root: Path,
    *,
    max_local_pages: int = 50,
) -> dict[str, Any]:
    """Invoke `/pdf-convert` v4.2 native `agy_batch_cli.py local-pass` (0% Gemini quota)."""
    cmd = [
        sys.executable,
        str(AGY_BATCH_CLI),
        "local-pass",
        "--file", str(pdf_path),
        "--output-dir", str(output_dir),
        "--state-root", str(state_root),
        "--max-local-pages", str(max_local_pages),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0:
        raise RuntimeError(f"local-pass failed ({proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run_agy_p_neon(
    pdf_path: Path,
    output_dir: Path,
    state_root: Path,
    *,
    model: str = "gemini-4-neon-medium",
    max_pages: int = 20,
    already_presplit: bool = False,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Hand bounded `/pdf-convert` task strictly to unmodified `agy [flags] -p` (Terms §6)."""
    prompt = (
        f'/pdf-convert --file "{pdf_path}" --output "{output_dir}" '
        f'--state-root "{state_root}" --max-pages {max_pages}'
    )
    if already_presplit:
        prompt += " Note: staged PDF is already pre-split from 2-up spreads; skip the 2-up split step."

    cmd = [
        "timeout", "-k", "120", "4200",
        "agy",
        "--model", model,
        "--print-timeout", "65m",
        "--dangerously-skip-permissions",
        "--sandbox",
        "--add-dir", str(state_root),
        "--add-dir", str(output_dir),
        "--add-dir", str(pdf_path.parent),
        "-p", prompt,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def cleanup_new_conversations(before_ids: set[str], marker: str, env: dict[str, str], keep_id: str = "") -> None:
    if not BRAIN_DIR.is_dir():
        return
    after_ids = {p.name for p in BRAIN_DIR.iterdir() if p.is_dir()}
    to_clean: list[str] = []
    for cid in sorted(after_ids - before_ids):
        if keep_id and cid == keep_id:
            continue
        tr = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if tr.is_file() and marker in tr.read_text(encoding="utf-8", errors="ignore"):
            to_clean.append(cid)
    if to_clean:
        subprocess.run(["agy", "conversations", "clean", "-y", *to_clean], capture_output=True, text=True, timeout=120, env=env)
        for cid in to_clean:
            if re.fullmatch(r"[0-9a-f-]{36}", cid) and cid != keep_id:
                shutil.rmtree(BRAIN_DIR / cid, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-supervisor autonomous /pdf-convert v4.2 tick worker for Hermes cron")
    parser.add_argument("--file", required=True, help="Local staged PDF file path to process")
    parser.add_argument("--output-dir", required=True, help="Output directory for .json/.md/.provenance.json")
    parser.add_argument("--state-root", required=True, help="State directory for batch checkpoints")
    parser.add_argument("--max-local-pages", type=int, default=50, help="Local Tier 0/1 pages per cron tick")
    parser.add_argument("--max-neon-pages", type=int, default=20, help="Gemini Neon pages per agy -p tick")
    parser.add_argument("--model", default="gemini-4-neon-medium", help="Primary Tier-2 agy model")
    parser.add_argument("--keep-conv-id", default="", help="Optional supervising conversation ID to never delete")
    args = parser.parse_args()

    pdf_path = Path(args.file).expanduser().resolve()
    out_dir = Path(args.output_dir).expanduser().resolve()
    state_root = Path(args.state_root).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)

    lock_path = state_root / ".hermes_worker.lock"
    with lock_path.open("w") as lk:
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "busy"}))
            return 0

        # Phase 1: Pure-Python Tier 0 + Tier 1 Local Pass (0.00% Gemini quota, Auto-Yield aware)
        local_res = run_local_pass_cli(pdf_path, out_dir, state_root, max_local_pages=args.max_local_pages)
        if local_res.get("status") in ("book_complete", "partial_cap", "yielded_for_render"):
            print(json.dumps(local_res, ensure_ascii=False))
            return 0

        # Phase 2: Only hard remaining pages (`needs_neon`) -> hand strictly to `agy [flags] -p`
        env = build_agy_env()
        quota_ok, qinfo = check_gemini_quota_ok(env, min_pct=5.0)
        if not quota_ok:
            print(json.dumps({"status": "parked_neon", "quota": qinfo, "remaining_neon_pages": local_res.get("remaining_neon_pages")}))
            return 0

        before_ids = {p.name for p in BRAIN_DIR.iterdir() if p.is_dir()} if BRAIN_DIR.is_dir() else set()
        proc = run_agy_p_neon(
            pdf_path,
            out_dir,
            state_root,
            model=args.model,
            max_pages=args.max_neon_pages,
            already_presplit=bool(local_res.get("split_performed")),
            env=env,
        )
        cleanup_new_conversations(before_ids, str(state_root), env, keep_id=args.keep_conv_id)
        print(json.dumps({"status": "neon_tick_done", "rc": proc.returncode, "local_res": local_res}, ensure_ascii=False))
        return 0 if proc.returncode in (0, 75) else proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())

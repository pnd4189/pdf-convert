"""Agy-native `run_workflow` script for `--no-swarm` / lightweight single-chapter PDF conversion.

Invoked via Antigravity's `run_workflow(ScriptPath=..., Args={...})`.
Uses `agy_batch_cli.py` for all deterministic O(1) RAM/disk state, lossless splitting,
CV scaffold routing, QA verification, streaming stitching, and immediate temp deletion,
and spawns a single-use disposable `await agent(...)` per 1-4 page slice so conversation
context never accumulates across hundreds of pages.

For exact live model+effort pinning (e.g., `gemini-4-neon-medium` + `gemini-4-hydrogen-low`
resolved dynamically via `swarm(action="models", all=True)` + `lib/model_selector.py`),
`/pdf-convert` uses the recycled micro-worker protocol documented in `SKILL.md`.
"""

import json
import shlex
from pathlib import Path

VENV = str(Path.home() / ".claude/skills/.venv/bin/python3")
CLI = str(Path(__file__).resolve().parent / "agy_batch_cli.py")

state_root = str(args["state_root"])
max_pages = int(args.get("max_pages", 0))
max_books = int(args.get("max_books", 0))
all_neon = bool(args.get("all_neon", False))
fast_tier = str(args.get("fast_tier", "inherit" if all_neon else "flash"))
heavy_tier = str(args.get("heavy_tier", "inherit"))

SLICE_SCHEMA = {
    "type": "object",
    "properties": {
        "written_pages": {"type": "array", "items": {"type": "integer"}},
        "ok": {"type": "boolean"},
        "note": {"type": "string"},
    },
    "required": ["written_pages", "ok"],
}

pages_done = 0
books_done = 0


async def _run_cli(sub_args):
    cmd = " ".join(shlex.quote(str(x)) for x in [VENV, CLI, *sub_args])
    out = await call_tool("run_command", CommandLine=cmd, WaitMsBeforeAsync=10000, toolSummary=f"pdf-convert {sub_args[0]}")
    # Extract the JSON object from run_command output
    start = out.find("{")
    end = out.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError(f"agy_batch_cli {sub_args[0]} returned non-JSON output: {out[:400]}")
    return json.loads(out[start : end + 1])


phase("Convert Slices")
while True:
    next_args = [
        "next-slice",
        "--state-root", state_root,
        "--pages-done-this-run", str(pages_done),
        "--books-done-this-run", str(books_done),
    ]
    if max_pages > 0:
        next_args.extend(["--max-pages", str(max_pages)])
    if max_books > 0:
        next_args.extend(["--max-books", str(max_books)])
    if all_neon:
        next_args.append("--all-neon")

    job = await _run_cli(next_args)
    status = job.get("status")
    if status in {"done", "limit_reached"}:
        log(f"Batch stopped cleanly: {status} ({job.get('reason', 'all complete')}), temp_bytes={job.get('temp_bytes')}")
        break
    if status == "book_failed":
        log(f"Isolated failed book {job.get('doc_key')}: {job.get('error')}")
        continue
    if status != "slice":
        raise RuntimeError(f"unexpected next-slice payload: {job}")

    role = job["role"]
    tier = heavy_tier if role == "heavy_vision" else fast_tier
    pids = job["page_ids"]
    png_list = "\n".join(f"  - {p}" for p in job["png_paths"])
    worker_prompt = (
        f"Extract PDF slice {job['slice_id']} of '{job['book_name']}' (part {job['part_index']}/{job['total_parts']}, role={role}).\n"
        f"1. Read {job['prompt_path']} and {job['render_manifest']}.\n"
        f"2. Read each rendered PNG image with read_file:\n{png_list}\n"
        f"3. For each page_id in {pids}, write verbatim grounded Markdown to {job['md_dir']}/page_<page_id>.md "
        f"(line 1 MUST be <!-- VISION_SOURCE: <png_path> sha256=<png_sha256> -->).\n"
        f"4. Call finish with {{\"written_pages\": {pids}, \"ok\": true}}."
    )
    try:
        await agent(
            worker_prompt,
            schema=SLICE_SCHEMA,
            role=f"OCR {job['book_name'][:24]} p{min(job['source_pages'])}-{max(job['source_pages'])} ({role})",
            model=tier,
        )
    except Exception as exc:
        log(f"Worker interrupted on {job['doc_key']} {job['slice_id']} (checkpoint preserved): {str(exc)[:200]}")
        try:
            await _run_cli(["pause-quota", "--state-root", state_root, "--reason", str(exc)[:200]])
        except Exception:
            pass
        break

    commit = await _run_cli([
        "commit-slice",
        "--state-root", state_root,
        "--slice-dir", job["slice_dir"],
        "--model-used", f"workflow:{tier}",
    ])
    pages_done += len(commit.get("promoted_pages") or [])
    if commit.get("book_complete"):
        books_done += 1
        log(f"BOOK DONE: {commit.get('final_output')} (temp_bytes={commit.get('temp_bytes')})")
    elif commit.get("escalated_to_heavy"):
        log(f"QA escalated page(s) {commit['escalated_to_heavy']} from fast_vision -> heavy_vision")

phase("Status")
final_status = await _run_cli(["status", "--state-root", state_root, "--json"])
log(final_status.get("health", "UNKNOWN"))
print(json.dumps(final_status, ensure_ascii=False, indent=2))

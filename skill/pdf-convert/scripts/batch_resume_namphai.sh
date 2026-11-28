#!/usr/bin/env bash
# batch_resume_namphai.sh — resume the Nam-phái batch safely.
#
# Interim driver: carries the logic proven over the earlier Nam-phái run, with
# the defects that run exposed fixed, until the plan in
# plans/260802-2114-pdf-convert-batch-mode-hardening/ folds it into
# `run-folder.sh --batch` with tests.
#
# What the earlier driver (/tmp/pdf_convert_v5.sh) got wrong, and what changed:
#
#   1. It decided "already converted?" by slugifying the filename stem.
#      Vietnamese diacritics slugify differently from the stored output names,
#      so it recognised 13 of 62 finished documents and would have re-converted
#      49 — burning paid quota and overwriting good output. Completion now comes
#      from lib/batch_manifest, keyed on the document number plus source digest.
#
#   2. It counted output FILES, not pages. When the pipeline failed it merged
#      whatever pages existed and logged success: 22 of its 62 "finished"
#      documents are short, one keeping 4 pages of 86. Completion now requires
#      the pages on disk to cover the source PDF.
#
#   3. It ran `systemctl --user stop 'pdfc-*'` and `pkill -f batch_supervisor`,
#      killing any user's supervisor regardless of owner. Cleanup now delegates
#      to sweep_orphaned_units(), which verifies ownership and refuses on
#      mismatch, and never touches a lease that is still running.
#
#   4. It called step3_merge.py directly with uncapped system python3. This
#      driver calls no post-processing; run-folder.sh's pipeline already runs
#      merge inside a bounded transient service.
#
#   5. Ghostscript can silently emit a short PDF (an out-of-range -dFirstPage
#      still exits 0), which is how several truncations began. Every split part
#      is now page-counted before it is converted.
set -uo pipefail

DRY_RUN=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  "") ;;
  *) echo "Usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

SOURCE_DIR="${PDF_BATCH_SOURCE:-/home/dung/ANTIGRAVITY/Nam phái (chưa convert)}"
OUTPUT_DIR="${PDF_OUTPUT_DIR:-/home/dung/ANTIGRAVITY/SÁCH CONVERT/Tử vi Nam phái (Tam hợp phái)}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="${PDF_BATCH_LOG:-/home/dung/ANTIGRAVITY/pdf_convert_namphai.log}"
STATE_ROOT="${PDF_STATE_ROOT:-${XDG_STATE_HOME:-$HOME/.local/state}/pdf-convert}"
MAX_PAGES="${PDF_BATCH_MAX_PAGES:-250}"
COOLDOWN="${PDF_BATCH_COOLDOWN:-30}"
BACKOFF="${PDF_BATCH_BACKOFF:-900}"
# Stop after this many documents are converted this run (0 = no limit). Useful
# for a short supervised trial before committing quota to the whole corpus.
MAX_FILES="${PDF_BATCH_MAX_FILES:-0}"

# The manifest is batch state, not a conversion artifact. Keeping it out of the
# library directory also keeps the supervisor's "state and output must not
# overlap" invariant true.
MANIFEST_DIR="$STATE_ROOT/batch"

PYTHON="${PDF_PYTHON:-$HOME/.claude/skills/.venv/bin/python3}"
# Fall back to the system interpreter only when no interpreter was requested.
# An explicit PDF_PYTHON that does not exist is an operator mistake: silently
# substituting a different interpreter would run the batch against the wrong
# dependency set.
if [ ! -x "$PYTHON" ]; then
  if [ -n "${PDF_PYTHON:-}" ]; then
    echo "pdf-convert: PDF_PYTHON không chạy được: $PDF_PYTHON" >&2
    exit 2
  fi
  PYTHON="$(command -v python3 2>/dev/null || true)"
fi
# Without a working interpreter every completion check would fail open and the
# whole corpus would be re-converted. Refuse to start instead.
if [ -z "$PYTHON" ] || ! "$PYTHON" -c 'import sys' 2>/dev/null; then
  echo "pdf-convert: không tìm thấy python khả dụng (PDF_PYTHON=${PDF_PYTHON:-unset})" >&2
  exit 2
fi
if ! "$PYTHON" -c "import sys; sys.path.insert(0, '$SCRIPT_DIR'); import lib.batch_manifest" 2>/dev/null; then
  echo "pdf-convert: không import được lib.batch_manifest từ $SCRIPT_DIR" >&2
  exit 2
fi

# Cap the supervisor's aggregate memory well below what the host can spare.
#
# The supervisor computes this once and freezes it, then re-validates the frozen
# value against current headroom before every stage. Left to derive its own cap
# from a quiet moment, it claims nearly all free memory — and the next time a
# browser or editor takes a gigabyte, the frozen cap no longer fits and the run
# dies with "current host available memory is below the safe launch reserve".
# Observed on 2026-08-03 at 18:53 with 22G still free.
#
# 12G leaves room for the desktop to breathe while staying far above the 4G a
# worker needs. Raise it via PDF_AGGREGATE_MEMORY_MAX for a machine with more
# headroom, or lower it when sharing the box.
export PDF_AGGREGATE_MEMORY_MAX="${PDF_AGGREGATE_MEMORY_MAX:-$((12 * 1024 * 1024 * 1024))}"
export PDF_SOFT_QA_POLICY="${PDF_SOFT_QA_POLICY:-allow-with-warning}"
export PDF_MODEL="${PDF_MODEL:-gemini-3.1-pro-high}"
export PDF_PARALLEL_SLICES="${PDF_PARALLEL_SLICES:-1}"
export PDF_OUTPUT_DIR="$OUTPUT_DIR"
export PDF_STATE_ROOT="$STATE_ROOT"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

SPLIT_DIR="$XDG_RUNTIME_DIR/pdf-split-work"

log() { echo "[$(date '+%F %H:%M:%S')] $*" | tee -a "$LOG_FILE" >&2; }

[ -d "$SOURCE_DIR" ] || { echo "pdf-convert: không thấy source: $SOURCE_DIR" >&2; exit 2; }

# Clear a batch ledger left behind by a killed run. The supervisor refuses to
# start while one exists ("an unfinished durable batch belongs to another
# invocation"), and it refuses per document, so every book fails in about two
# seconds — nine in a row after a pkill on 2026-08-03, none of which reached the
# model. Only an "aborted" ledger is cleared; a "running" one belongs to a live
# batch and must be left alone.
clear_aborted_batch_ledger() {
  local ledger="$STATE_ROOT/active-batch.json"
  [ -f "$ledger" ] || return 0
  if [ -n "$(pgrep -f 'batch_supervisor' 2>/dev/null)" ]; then
    echo "pdf-convert: có supervisor đang chạy — không dọn ledger" >&2
    return 0
  fi
  "$PYTHON" - "$ledger" <<'PY'
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
try:
    status = json.loads(path.read_text(encoding="utf-8")).get("status")
except (OSError, json.JSONDecodeError):
    status = "unreadable"
if status in {"aborted", "unreadable"}:
    path.unlink(missing_ok=True)
    path.with_name(f".{path.name}.lock").unlink(missing_ok=True)
    print(f"[ledger] đã dọn batch cũ (status={status})", file=sys.stderr)
else:
    print(f"[ledger] giữ nguyên (status={status})", file=sys.stderr)
PY
}
clear_aborted_batch_ledger 2>>"$LOG_FILE"

# Drop a per-file budget ledger whose slices have spent all three attempts and
# produced nothing. Attempts are reserved before the model is called, so a run
# that dies upstream — an aborted batch ledger, a mid-run agy update — still
# burns them. 049 reached 83 spent launches across five dead slices without a
# single page, and every retry after that failed instantly with "session-launch
# budget exhausted": the driver would keep picking it and never move on.
#
# Only ledgers with no markdown to lose are cleared. A job holding pages (069
# part2 has 92) is left alone; discarding it would throw away real work.
clear_spent_job_ledgers() {
  "$PYTHON" - "$STATE_ROOT" <<'PY' 2>>"$LOG_FILE"
import json, shutil, sys
from pathlib import Path

SPENT = 3
state = Path(sys.argv[1])
jobs = state / "jobs"
if not jobs.is_dir():
    raise SystemExit(0)

for job in sorted(jobs.iterdir()):
    if not job.is_dir():
        continue
    try:
        budget = json.loads((job / "runtime-budget.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        continue
    launches = budget.get("slice_launches") or {}
    if not any(count >= SPENT for count in launches.values()):
        continue
    work = state / "work" / job.name
    pages = list(work.rglob("page_*.md")) + list((job / "pages").glob("page_*.md"))
    name = "?"
    try:
        name = json.loads((job / "checkpoint.json").read_text(encoding="utf-8")).get("source", "?")
        name = name.rsplit("/", 1)[-1]
    except (OSError, json.JSONDecodeError):
        pass
    if pages:
        print(f"[ledger] {name}: {len(pages)} trang đã có — giữ lại, không dọn", file=sys.stderr)
        continue
    shutil.rmtree(job, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)
    spent = sum(1 for c in launches.values() if c >= SPENT)
    print(f"[ledger] {name}: {spent} slice cạn lượt, 0 trang — đã dọn để chạy lại", file=sys.stderr)
PY
}
clear_spent_job_ledgers
mkdir -p "$OUTPUT_DIR" "$SPLIT_DIR" "$MANIFEST_DIR" || exit 2
[ -w "$OUTPUT_DIR" ] || { echo "pdf-convert: không ghi được vào $OUTPUT_DIR" >&2; exit 2; }

# Run a bookkeeping helper against lib/batch_manifest.
manifest_py() {
  "$PYTHON" -c "
import sys
sys.path.insert(0, '$SCRIPT_DIR')
exec(sys.stdin.read())
" "$@"
}

# ---------------------------------------------------------------- housekeeping

# Stop only what a previous run of *this* batch left behind.
#
# The supervisor already ships the correct primitive: sweep_orphaned_units()
# stops units whose `pdfc-<owner>-` prefix AND lease owner both prove ownership,
# and raises if the lease belongs to someone else. A live supervisor holds its
# lease with status "running", so a concurrent batch is never swept.
cleanup_own_units() {
  local rc=0
  manifest_py "$STATE_ROOT/owner-lease.json" <<'PY' 2>>"$LOG_FILE" || rc=$?
import json, sys
from pathlib import Path
from lib.resource_service import sweep_orphaned_units

lease_path = Path(sys.argv[1])
if not lease_path.exists():
    raise SystemExit(0)
try:
    lease = json.loads(lease_path.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    raise SystemExit(0)
owner = lease.get("owner")
if not isinstance(owner, str) or not owner:
    raise SystemExit(0)
if lease.get("status") == "running":
    print(f"[cleanup] lease {owner} vẫn running — không dọn", file=sys.stderr)
    raise SystemExit(0)
stopped = sweep_orphaned_units(owner, lease)
if stopped:
    print(f"[cleanup] đã dọn {len(stopped)} unit của owner {owner}", file=sys.stderr)
PY
  [ "$rc" -eq 0 ] || log "   ⚠ cleanup báo lỗi (rc=$rc) — xem log, vẫn chạy tiếp"
  # Scope the reset so other user units keep their failed state.
  systemctl --user reset-failed 'pdfc-*' 2>/dev/null || true
}

# ---------------------------------------------------------------- identity

# Document number is the stable identity across splits, diacritics, and the
# job_id in output filenames. Source files are named "NNN - title.pdf".
doc_number() { printf '%s' "$1" | grep -oE '^[0-9]{3}' | head -1; }

sha256_of() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

page_count_of() {
  local pdf="$1" pages
  pages=$(pdfinfo "$pdf" 2>/dev/null | awk '/^Pages:/{print $2}')
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(pdfinfo -upw "" "$pdf" 2>/dev/null | awk '/^Pages:/{print $2}')
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(qpdf --show-npages "$pdf" 2>/dev/null)
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(grep -ac "/Type[[:space:]]*/Page[^s]" "$pdf" 2>/dev/null)
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=0
  printf '%s' "$pages"
}

# ---------------------------------------------------------------- completion

# Exit 0 = already converted with full page coverage, 1 = needs conversion.
# Outputs produced before the manifest existed are adopted here, but only when
# their pages cover the source.
is_converted() {
  local num="$1" basename="$2" digest="$3" pages="$4"
  [ -n "$num" ] || return 1
  manifest_py "$MANIFEST_DIR" "$OUTPUT_DIR" "$num" "$basename" "$digest" "$pages" <<'PY' 2>>"$LOG_FILE"
import sys
from lib.batch_manifest import ManifestError, adopt_existing_outputs, is_complete, quarantine

state_dir, out_dir, num, basename, digest, pages = sys.argv[1:7]
pages = int(pages)
try:
    if is_complete(state_dir, out_dir, num, digest, pages):
        raise SystemExit(0)
    if adopt_existing_outputs(state_dir, out_dir, num, source_basename=basename,
                              source_sha256=digest, source_pages=pages):
        raise SystemExit(0)
except ManifestError as error:
    # A corrupt manifest must not be read as "nothing is done" — that would
    # re-convert the whole corpus. Quarantine it and rebuild from disk.
    spoiled = quarantine(state_dir)
    print(f"[manifest] hỏng ({error}); đã tách sang {spoiled}", file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(1)
PY
}

# Record a finished document. Refuses anything short of full page coverage, so
# an interrupted or truncated conversion is retried on the next run.
record_done() {
  local num="$1" basename="$2" digest="$3" pages="$4" parts="$5"; shift 5
  manifest_py "$MANIFEST_DIR" "$OUTPUT_DIR" "$num" "$basename" "$digest" "$pages" "$parts" "$@" \
    <<'PY' 2>>"$LOG_FILE"
import sys
from lib.batch_manifest import ManifestError, record

state_dir, out_dir, num, basename, digest, pages, parts = sys.argv[1:8]
outputs = sys.argv[8:]
if not outputs:
    print(f"[manifest] {num}: không có output để ghi nhận", file=sys.stderr)
    raise SystemExit(1)
try:
    record(state_dir, out_dir, num, source_basename=basename, source_sha256=digest,
           source_pages=int(pages), outputs=outputs, parts=int(parts))
except ManifestError as error:
    print(f"[manifest] {num}: {error}", file=sys.stderr)
    raise SystemExit(1)
PY
}

# Output filenames carry a job_id the driver cannot predict, so a document's
# outputs are found by listing what appeared for its number.
outputs_for() {
  manifest_py "$OUTPUT_DIR" "$1" <<'PY' 2>>"$LOG_FILE"
import sys
from lib.batch_manifest import find_outputs
for name in find_outputs(sys.argv[1], sys.argv[2]):
    print(name)
PY
}

# ---------------------------------------------------------------- conversion

# One conversion attempt. Exit 75 signals "quota/rate limited, back off".
# The attempt's own output is captured separately so quota detection cannot be
# confused by unrelated lines already in the shared log.
convert_one() {
  local pdf="$1" label="$2" rc attempt_log reason
  attempt_log="$(mktemp "${TMPDIR:-/tmp}/pdfconv-attempt.XXXXXX")"
  log "   → convert: $label"
  cleanup_own_units
  bash "$REPO_DIR/run-folder.sh" --file "$pdf" >"$attempt_log" 2>&1
  rc=$?
  cat "$attempt_log" >>"$LOG_FILE"
  if [ "$rc" -eq 0 ]; then
    rm -f "$attempt_log"
    log "   ✅ xong: $label"
    return 0
  fi
  if grep -qiE "quota|rate.?limit|429|resource_exhausted" "$attempt_log"; then
    rm -f "$attempt_log"
    log "   ⏳ quota/rate limit ở: $label"
    return 75
  fi
  # Surface the pipeline's own reason. Without it the log records only
  # "fail (rc=1)" and every diagnosis has to be reconstructed from journalctl,
  # which is how three separate causes stayed hidden behind one message.
  reason="$(grep -oE 'pdf-convert:.*|safe PDF worker:.*' "$attempt_log" | tail -1 | cut -c1-160)"
  rm -f "$attempt_log"
  log "   ❌ fail (rc=$rc): $label"
  [ -n "$reason" ] && log "      lý do: $reason"
  return 1
}

# Convert one target, retrying only on quota exhaustion.
attempt_file() {
  local target="$1" label="$2" tries=0 rc
  while [ "$tries" -lt 3 ]; do
    convert_one "$target" "$label"; rc=$?
    [ "$rc" -eq 75 ] || return "$rc"
    tries=$((tries + 1))
    log "   ⏳ nghỉ ${BACKOFF}s rồi thử lại ($tries/3)"
    sleep "$BACKOFF"
  done
  log "   ❌ vẫn bị giới hạn sau 3 lần: $label"
  return 1
}

# ---------------------------------------------------------------- main

log "=========================================="
log " Nam phái resume | model=$PDF_MODEL | cooldown=${COOLDOWN}s"
log " out:      $OUTPUT_DIR"
log " manifest: $MANIFEST_DIR"
log "=========================================="

mapfile -t FILES < <(cd "$SOURCE_DIR" && for f in *.pdf; do
  [ -f "$f" ] && printf '%s|%s\n' "$(stat -c%s "$f" 2>/dev/null || echo 0)" "$f"
done | sort -t'|' -k1 -n | cut -d'|' -f2-)

total=${#FILES[@]}
idx=0; ok=0; skip=0; fail=0

for fname in "${FILES[@]}"; do
  idx=$((idx + 1))
  num="$(doc_number "$fname")"
  src="$SOURCE_DIR/$fname"

  if [ -z "$num" ]; then
    log ">>> [$idx/$total] $fname — ⏭ bỏ qua: tên không có số hiệu 'NNN - '"
    skip=$((skip + 1)); continue
  fi

  digest="$(sha256_of "$src")"
  if [ -z "$digest" ]; then
    log ">>> [$idx/$total] $fname — ⏭ bỏ qua: không đọc được file"
    skip=$((skip + 1)); continue
  fi

  pages="$(page_count_of "$src")"
  if [ "$pages" -le 0 ]; then
    log ">>> [$idx/$total] $fname — ⏭ bỏ qua: không đọc được số trang (PDF mã hoá/hỏng)"
    skip=$((skip + 1)); continue
  fi

  if is_converted "$num" "$fname" "$digest" "$pages"; then
    skip=$((skip + 1)); continue
  fi

  size_bytes="$(stat -c%s "$src" 2>/dev/null || echo 0)"

  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$pages" -le "$MAX_PAGES" ]; then
      plan="1 phần"
    else
      plan="$(( (pages + MAX_PAGES - 1) / MAX_PAGES )) phần"
    fi
    log ">>> [$idx/$total] SẼ CONVERT: $fname (${pages}p, $((size_bytes / 1048576))MB, $plan)"
    fail=$((fail + 1))   # counted as "chưa xong" for the summary
    continue
  fi

  # The supervisor freezes its aggregate memory cap at startup and re-checks it
  # against current host headroom before every stage. Ordinary desktop memory
  # movement can make that frozen cap no longer fit, and it exits with "current
  # host available memory is below the safe launch reserve" — leaving an
  # 'aborted' batch ledger that makes every later book fail in two seconds.
  # Clearing it here, between books, keeps one memory blip from killing the run.
  clear_aborted_batch_ledger 2>>"$LOG_FILE"

  log ""
  log ">>> [$idx/$total] $fname (${pages}p, $((size_bytes / 1048576))MB)"

  # Outputs that already exist for this number before we start. A truncated
  # conversion from an earlier driver sits beside the new one under a different
  # slugified name, and counting both would let a short run pass by borrowing
  # the old file's pages (076: 8 stale pages + 120 fresh counted as 128/120).
  mapfile -t pre_existing < <(outputs_for "$num")

  n_parts=1
  converted=0
  if [ "$pages" -le "$MAX_PAGES" ]; then
    attempt_file "$src" "$fname" && converted=1
  else
    # Split to stay under SESSION_LAUNCHES_PER_FILE=256 (one agy session per slice).
    n_parts=$(( (pages + MAX_PAGES - 1) / MAX_PAGES ))
    span=$(( (pages + n_parts - 1) / n_parts ))
    # Use Python for unicode-safe sanitization (sed breaks multibyte UTF-8)
    stem="$("$PYTHON" -c "
import sys, re
fname = sys.argv[1]
stem = re.sub(r'[^a-zA-Z0-9_-]', '_', fname[:-4])  # remove .pdf
print(stem[:40])
" "${fname%.pdf}")"
    log "   ✂ tách ${pages}p → $n_parts phần (~${span}p)"
    part_ok=1
    for i in $(seq 1 "$n_parts"); do
      start=$(( (i - 1) * span + 1 )); end=$(( i * span ))
      [ "$end" -gt "$pages" ] && end="$pages"
      expected=$(( end - start + 1 ))
      part="$SPLIT_DIR/${num}_${stem}_part${i}.pdf"
      rm -f "$part"
      if ! gs -dBATCH -dNOPAUSE -dQUIET -sDEVICE=pdfwrite \
              -dFirstPage="$start" -dLastPage="$end" \
              -sOutputFile="$part" -f "$src" 2>>"$LOG_FILE"; then
        log "   ❌ gs lỗi ở phần $i"; part_ok=0; break
      fi
      # gs exits 0 even when the range lands outside the document, so verify the
      # part actually holds the pages asked for. Several truncated books in the
      # library began exactly here.
      got="$(page_count_of "$part")"
      if [ "$got" -ne "$expected" ]; then
        log "   ⚠ gs cắt cụt phần $i (${got}/${expected}) — thử pypdf fallback"
        rm -f "$part"
        if ! "$PYTHON" - "$src" "$part" "$start" "$end" <<'PY' 2>>"$LOG_FILE"; then
import sys
from pypdf import PdfReader, PdfWriter
src, out, first, last = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
reader = PdfReader(src, strict=False)
writer = PdfWriter()
for page_idx in range(first - 1, min(last, len(reader.pages))):
    writer.add_page(reader.pages[page_idx])
with open(out, "wb") as f:
    writer.write(f)
PY
          log "   ❌ pypdf cũng lỗi ở phần $i — dừng cuốn này"
          rm -f "$part"; part_ok=0; break
        fi
        got="$(page_count_of "$part")"
        if [ "$got" -ne "$expected" ]; then
          log "   ❌ phần $i vẫn cụt sau pypdf: ${got}/${expected} trang — dừng cuốn này"
          rm -f "$part"; part_ok=0; break
        fi
        log "   ✓ pypdf fallback thành công phần $i"
      fi
      log "   phần $i/$n_parts: trang $start-$end (${got}p)"
      attempt_file "$part" "$fname part$i/$n_parts" || part_ok=0
      rm -f "$part"
      [ "$part_ok" -eq 1 ] || break
      sleep "$COOLDOWN"
    done
    [ "$part_ok" -eq 1 ] && converted=1
  fi

  # Record only when every part landed AND the pages cover the source. A
  # half-converted book stays unrecorded so the next run picks it up.
  if [ "$converted" -eq 1 ]; then
    mapfile -t all_now < <(outputs_for "$num")
    # Record only what this run produced, so coverage reflects this conversion.
    mapfile -t produced < <(
      printf '%s\n' "${all_now[@]}" | grep -vxF -f <(printf '%s\n' "${pre_existing[@]}") 2>/dev/null
    )
    # A rerun that overwrote its own output in place produces no new name.
    [ "${#produced[@]}" -eq 0 ] && produced=("${all_now[@]}")
    if [ "${#produced[@]}" -gt 0 ] \
       && record_done "$num" "$fname" "$digest" "$pages" "$n_parts" "${produced[@]}"; then
      ok=$((ok + 1))
      log "   📝 ghi nhận $num: ${#produced[@]} output / ${pages} trang"
    else
      fail=$((fail + 1))
      log "   ⚠ $num convert xong nhưng chưa đủ trang — lần sau sẽ chạy lại"
    fi
  else
    fail=$((fail + 1))
  fi

  cleanup_own_units
  log ">>> tiến độ: $idx/$total | ok=$ok skip=$skip fail=$fail"

  attempted=$((ok + fail))
  if [ "$DRY_RUN" -eq 0 ] && [ "$MAX_FILES" -gt 0 ] && [ "$attempted" -ge "$MAX_FILES" ]; then
    log ""
    log "⏹ dừng theo PDF_BATCH_MAX_FILES=$MAX_FILES (đã xử lý $attempted tài liệu)"
    break
  fi

  sleep "$COOLDOWN"
done

rm -rf "${SPLIT_DIR:?}"/* 2>/dev/null
log ""
log "=========================================="
log " KẾT THÚC | ok=$ok skip=$skip fail=$fail"
log "=========================================="

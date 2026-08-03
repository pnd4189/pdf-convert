#!/usr/bin/env bash
# pdf-batch-status.sh — one status block for the Nam-phái PDF batch.
#
# Read by a Hermes cron job: the agent reads this stdout and decides whether to
# intervene. Read-only — it starts nothing, kills nothing, writes nothing.
#
# Progress is measured in PAGES, not files. The previous run reported 62 of 106
# documents finished when 22 of them were truncated (one kept 4 pages of 86),
# because its fallback merged whatever pages existed and logged success. File
# counts hide that; page coverage does not.
set -uo pipefail

SOURCE_DIR="/home/dung/ANTIGRAVITY/Nam phái (chưa convert)"
OUTPUT_DIR="/home/dung/ANTIGRAVITY/SÁCH CONVERT/Tử vi Nam phái (Tam hợp phái)"
STATE_ROOT="${PDF_STATE_ROOT:-$HOME/.local/state/pdf-convert}"
LOG="/home/dung/ANTIGRAVITY/pdf_convert_namphai.log"
DRIVER="/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/batch_resume_namphai.sh"
PYTHON="$HOME/.claude/skills/.venv/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

now=$(date +%s)
echo "=== PDF BATCH: Nam phái ==="
echo "time: $(date '+%F %H:%M')"

# ---- coverage: the number that actually matters ---------------------------
# Tee the coverage lines so the verdict at the end can re-read the counts;
# a heredoc runs in its own process and cannot set shell variables.
SUMMARY_FILE="$(mktemp "${TMPDIR:-/tmp}/pdf-status.XXXXXX")"
trap 'rm -f "$SUMMARY_FILE"' EXIT
"$PYTHON" - "$SOURCE_DIR" "$OUTPUT_DIR" 2>/dev/null <<'PY' | tee "$SUMMARY_FILE"
import glob, json, os, re, sys
src_dir, out_dir = sys.argv[1:3]
try:
    import fitz
except ImportError:
    print("coverage: (PyMuPDF missing)"); raise SystemExit

def out_pages(path):
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception:
        return 0
    md = d.get("metadata") or {}
    n = md.get("total_pages")
    return n if isinstance(n, int) else len(d.get("split_level") or [])

done = short = todo = 0
short_list = []
for pdf in sorted(glob.glob(os.path.join(src_dir, "*.pdf"))):
    m = re.match(r"^(\d{3})", os.path.basename(pdf))
    if not m:
        continue
    num = m.group(1)
    try:
        doc = fitz.open(pdf); total = doc.page_count; doc.close()
    except Exception:
        continue
    outs = [p for p in glob.glob(os.path.join(out_dir, f"{num}*.json"))
            if not p.endswith((".provenance.json", ".quality.json"))]
    if not outs:
        todo += 1; continue
    got = sum(out_pages(p) for p in outs)
    if total and got >= total * 0.95:
        done += 1
    else:
        short += 1
        short_list.append(f"{num}({got}/{total})")

print(f"documents: {done} đủ | {short} thiếu trang | {todo} chưa làm  (tổng {done+short+todo})")
if short_list:
    print(f"thiếu trang: {' '.join(short_list[:12])}")
PY

# ---- is the driver running? ----------------------------------------------
keeper_pid=$(pgrep -f "batch_keeper" 2>/dev/null | head -1)
driver_pid=$(pgrep -f "batch_resume_namphai" 2>/dev/null | head -1)
echo "keeper: ${keeper_pid:-KHÔNG CHẠY}"
echo "driver: ${driver_pid:-KHÔNG CHẠY}"
# The keeper restarts the driver on its own, so a missing driver is only a
# problem when the keeper is missing too.
if [ -n "$keeper_pid" ] && [ -z "$driver_pid" ]; then
  echo "→ driver đang được keeper khởi động lại — KHÔNG cần can thiệp"
fi

# The model runs as agy.real inside a transient service, not as "agy -p", so
# matching the launcher's command line finds nothing even mid-conversion. The
# authoritative signal is the vision unit: while one is active, a slice is being
# read and the run must be left alone.
vision_unit=$(systemctl --user list-units 'pdfc*vision*' --no-legend --plain --state=running 2>/dev/null | awk '{print $1}' | head -1)
stages=$(systemctl --user list-units 'pdfc*' --no-legend --plain --state=running 2>/dev/null | wc -l)
if [ -n "$vision_unit" ]; then
  echo "vision: ĐANG CHẠY ($(echo "$vision_unit" | grep -oE '[0-9]{5}-vision-[0-9]+' || echo "$vision_unit"))"
else
  echo "vision: none"
fi
echo "pipeline units đang chạy: $stages"

# ---- supervisor lease -----------------------------------------------------
"$PYTHON" - "$STATE_ROOT/owner-lease.json" <<'PY' 2>/dev/null
import json, sys, time
from pathlib import Path
p = Path(sys.argv[1])
if not p.exists():
    print("lease: (chưa có)"); raise SystemExit
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    print("lease: (không đọc được)"); raise SystemExit
age = int(time.time() - d.get("heartbeat", 0))
print(f"lease: {d.get('status')} | owner={d.get('owner')} | heartbeat {age}s trước")
PY

# ---- current file progress ------------------------------------------------
if [ -f "$LOG" ]; then
  current=$(grep -oE '>>> \[[0-9]+/[0-9]+\] .*' "$LOG" 2>/dev/null | tail -1 | cut -c1-110)
  [ -n "$current" ] && echo "đang xử lý: $current"
  last_mod=$(( (now - $(stat -c %Y "$LOG" 2>/dev/null || echo "$now")) / 60 ))
  echo "log im lặng: ${last_mod} phút"

  # The driver only logs once a whole book finishes, so log silence says nothing
  # about progress. Slice work advances every minute or two; its mtime is the
  # signal that separates "reading a long book" from "hung".
  newest_work=$(find "$STATE_ROOT/work" -mindepth 2 -maxdepth 4 -newermt '-3 minutes' 2>/dev/null | head -1)
  active_slice=$(ls -td "$STATE_ROOT"/work/*/slice-* 2>/dev/null | head -1)
  if [ -n "$active_slice" ]; then
    age=$(( (now - $(stat -c %Y "$active_slice" 2>/dev/null || echo "$now")) / 60 ))
    echo "slice hiện tại: $(basename "$active_slice") (thay đổi ${age} phút trước)"
    [ -n "$newest_work" ] && echo "→ pipeline ĐANG TIẾN TRIỂN" || echo "→ slice không đổi 3+ phút"
    # How far into the book we are. resume.json only stamps a page once its
    # whole slice passes QA, so counting stamped pages reads 0 mid-slice and
    # looks like a stall; the furthest slice the budget ledger has touched is
    # the honest measure of progress.
    job_dir="$(dirname "$active_slice")"
    job_id="$(basename "$job_dir")"
    "$PYTHON" - "$STATE_ROOT/jobs/$job_id" <<'PY' 2>/dev/null
import json, sys
from pathlib import Path
job = Path(sys.argv[1])
try:
    budget = json.loads((job / "runtime-budget.json").read_text(encoding="utf-8"))
    resume = json.loads((job / "resume.json").read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    raise SystemExit(0)
slices = budget.get("slice_launches") or {}
if not slices:
    raise SystemExit(0)
total = resume.get("page_count", 0)
# Completed pages, not the furthest slice touched: a slice that failed still
# appears in the launch ledger, so the furthest one overstates progress badly
# (060 read as 158/222 while 42 pages were actually done).
pages = resume.get("pages") or {}
complete = sum(1 for p in pages.values()
               if isinstance(p, dict) and p.get("status") == "complete")
print(f"cuốn này: {complete}/{total} trang xong | lượt đã dùng {budget.get('launches_used', '?')}")
spent = [k for k, v in slices.items() if v >= 3]
if spent:
    print(f"⚠ slice CẠN LƯỢT (đọc từ ledger, không phải từ log): {' '.join(sorted(spent)[:4])}")
else:
    print("slice cạn lượt: không có")
PY
  fi
  echo "phiên này: ok=$(grep -c '📝 ghi nhận' "$LOG" 2>/dev/null) ghi nhận | $(grep -c '❌' "$LOG" 2>/dev/null) lỗi | $(grep -c '⏳ nghỉ' "$LOG" 2>/dev/null) lần backoff quota"
else
  echo "log: chưa có ($LOG)"
fi

# ---- machine health -------------------------------------------------------
echo "ram_avail: $(LANG=C free -g | awk '/^Mem:/ {print $7}')G | disk_free: $(df -h / | awk 'NR==2 {print $4}')"

# ---- recent activity ------------------------------------------------------
# ---- verdict --------------------------------------------------------------
# One line the monitor can act on directly. Reading raw signals and deciding for
# itself is where a watcher goes wrong: on 2026-08-03 a monitor called a healthy
# run stalled because vision was matched by process name, and called a stale log
# line a live alarm. The rules for combining these signals belong here, beside
# the signals, not in a prompt that drifts.
#
# The keeper restarts a dead driver within ~2 minutes, so "driver gone" is only
# an emergency when the keeper is gone too. What the keeper cannot see is a
# driver that is alive but no longer advancing — that is the case worth waking
# someone for.
done_n="$(grep -oE '^documents: [0-9]+' "$SUMMARY_FILE" 2>/dev/null | grep -oE '[0-9]+' || echo 0)"
total_n="$(grep -oE 'tổng [0-9]+' "$SUMMARY_FILE" 2>/dev/null | grep -oE '[0-9]+' || echo 0)"
[ -n "$done_n" ] || done_n=0
[ -n "$total_n" ] || total_n=0

slice_stale_min=0
if [ -n "${active_slice:-}" ]; then
  slice_stale_min=$(( (now - $(stat -c %Y "$active_slice" 2>/dev/null || echo "$now")) / 60 ))
fi
log_stale_min="${last_mod:-0}"

if [ "$done_n" -ge "$total_n" ] 2>/dev/null; then
  echo "HEALTH: XONG — toàn bộ $total_n cuốn đã đủ trang"
elif [ -z "$keeper_pid" ] && [ -z "$driver_pid" ]; then
  echo "HEALTH: CHẾT — cả keeper lẫn driver đều không chạy, cần khởi động keeper"
elif [ -z "$keeper_pid" ]; then
  echo "HEALTH: THIẾU KEEPER — driver còn chạy nhưng không ai khởi động lại nếu nó chết"
elif [ -z "$driver_pid" ]; then
  echo "HEALTH: OK — keeper đang khởi động lại driver, chờ 2 phút"
elif [ -n "$vision_unit" ] || [ "$slice_stale_min" -lt 15 ]; then
  echo "HEALTH: OK — đang convert"
elif [ "$slice_stale_min" -ge 45 ] && [ "$log_stale_min" -ge 45 ]; then
  echo "HEALTH: TREO — driver sống nhưng slice đứng yên ${slice_stale_min} phút, keeper không phát hiện được"
else
  echo "HEALTH: CHỜ — slice đứng ${slice_stale_min} phút, chưa đủ ngưỡng 45 phút để coi là treo"
fi

if [ -f "$LOG" ]; then
  # The log spans every run since the batch began, including failures already
  # diagnosed and fixed. An agent that greps the whole file will surface a
  # months-old error as if it were current — that happened on 2026-08-03, when a
  # "made no QA progress" line from 09:47 was reported as a live alarm hours
  # after the cause was fixed. Only the tail is authoritative; exhausted-slice
  # state comes from the ledger above, never from log text.
  echo "--- log 5 dòng cuối (CHỈ đọc phần này; lỗi cũ hơn đã được sửa) ---"
  tail -5 "$LOG" 2>/dev/null | cut -c1-130
fi
exit 0

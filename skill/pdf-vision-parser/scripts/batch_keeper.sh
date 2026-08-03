#!/usr/bin/env bash
# batch_keeper.sh — keep the Nam-phái batch running unattended.
#
# The driver converts one book at a time and exits when the list is done, but
# several conditions stop it early and none of them are fatal to the work
# already on disk:
#
#   * the supervisor's frozen memory cap stops fitting current host headroom
#     and it exits, leaving an aborted batch ledger;
#   * agy updates itself mid-run and the pipeline refuses to continue against a
#     changed binary;
#   * a slice spends all three attempts and the book is abandoned.
#
# Every one of those is recoverable by restarting the driver, which skips books
# already converted and resumes a partly-converted one from its last complete
# page. This keeper does exactly that, with a backoff so a genuinely broken
# setup does not spin, and stops the moment every book is covered.
#
# Run detached:
#   setsid bash batch_keeper.sh </dev/null >/dev/null 2>&1 & disown
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRIVER="$SCRIPT_DIR/batch_resume_namphai.sh"
SOURCE_DIR="${PDF_BATCH_SOURCE:-/home/dung/ANTIGRAVITY/Nam phái (chưa convert)}"
OUTPUT_DIR="${PDF_OUTPUT_DIR:-/home/dung/ANTIGRAVITY/SÁCH CONVERT/Tử vi Nam phái (Tam hợp phái)}"
LOG="${PDF_KEEPER_LOG:-/home/dung/ANTIGRAVITY/pdf_convert_keeper.log}"
CHECK_EVERY="${PDF_KEEPER_INTERVAL:-120}"
export PDF_BATCH_COOLDOWN="${PDF_BATCH_COOLDOWN:-300}"

# Give up only after this many restarts that produced nothing. A healthy run
# restarts occasionally and keeps converting; a broken one restarts and stalls.
MAX_BARREN_RESTARTS="${PDF_KEEPER_MAX_BARREN:-5}"
BACKOFF_BASE=60
BACKOFF_MAX=1800

PYTHON="${PDF_PYTHON:-$HOME/.claude/skills/.venv/bin/python3}"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

log() { echo "[$(date '+%F %H:%M:%S')] $*" | tee -a "$LOG" >&2; }

# Books whose converted pages cover their source. The only measure of progress
# that matters, and the loop's stop condition.
covered_count() {
  "$PYTHON" - "$SOURCE_DIR" "$OUTPUT_DIR" <<'PY' 2>/dev/null
import glob, json, os, re, sys
src_dir, out_dir = sys.argv[1:3]
try:
    import fitz
except ImportError:
    print(-1); raise SystemExit

def pages_in(path):
    try:
        payload = json.load(open(path, encoding="utf-8"))
    except Exception:
        return 0
    meta = payload.get("metadata") or {}
    n = meta.get("total_pages")
    return n if isinstance(n, int) else len(payload.get("split_level") or [])

covered = 0
for pdf in glob.glob(os.path.join(src_dir, "*.pdf")):
    match = re.match(r"^(\d{3})", os.path.basename(pdf))
    if not match:
        continue
    try:
        doc = fitz.open(pdf); total = doc.page_count; doc.close()
    except Exception:
        continue
    outs = [p for p in glob.glob(os.path.join(out_dir, f"{match.group(1)}*.json"))
            if not p.endswith((".provenance.json", ".quality.json"))]
    if total and sum(pages_in(p) for p in outs) >= total * 0.95:
        covered += 1
print(covered)
PY
}

total_books() { ls "$SOURCE_DIR"/*.pdf 2>/dev/null | wc -l; }

driver_running() { pgrep -f "batch_resume_namphai" >/dev/null 2>&1; }

start_driver() {
  setsid bash "$DRIVER" </dev/null >/dev/null 2>&1 &
  disown
}

[ -x "$PYTHON" ] || { echo "keeper: không có python" >&2; exit 2; }
[ -f "$DRIVER" ] || { echo "keeper: không thấy driver: $DRIVER" >&2; exit 2; }
# Refuse to run two keepers: both would restart the driver and race. A lock file
# holding a live pid is the only reliable test — matching the process name also
# catches this shell, its subshells, and any wrapper that spawned it.
KEEPER_LOCK="${XDG_RUNTIME_DIR:-/tmp}/pdf-batch-keeper.pid"
if [ -f "$KEEPER_LOCK" ]; then
  other="$(cat "$KEEPER_LOCK" 2>/dev/null)"
  if [ -n "$other" ] && [ "$other" != "$$" ] && kill -0 "$other" 2>/dev/null; then
    echo "keeper: đã có keeper khác đang chạy (pid $other)" >&2
    exit 2
  fi
fi
echo "$$" > "$KEEPER_LOCK"
trap 'rm -f "$KEEPER_LOCK"' EXIT

TOTAL="$(total_books)"
log "=========================================="
log " KEEPER khởi động | $TOTAL cuốn | kiểm tra mỗi ${CHECK_EVERY}s"
log "=========================================="

barren=0
last_covered="$(covered_count)"
log "xuất phát: $last_covered/$TOTAL cuốn đủ trang"

while true; do
  covered="$(covered_count)"

  if [ "$covered" -ge "$TOTAL" ] 2>/dev/null; then
    log "✅ HOÀN TẤT $covered/$TOTAL — keeper dừng"
    exit 0
  fi

  if driver_running; then
    # Any gain resets the patience counter: the run is working, however slowly.
    if [ "$covered" -gt "$last_covered" ] 2>/dev/null; then
      log "tiến độ: $last_covered → $covered/$TOTAL cuốn"
      last_covered="$covered"
      barren=0
    fi
    sleep "$CHECK_EVERY"
    continue
  fi

  # Driver is gone. Either it finished the list, or something stopped it.
  if [ "$covered" -gt "$last_covered" ] 2>/dev/null; then
    log "driver dừng sau khi hoàn tất thêm sách ($last_covered → $covered)"
    last_covered="$covered"
    barren=0
  else
    barren=$((barren + 1))
    log "driver dừng, chưa thêm cuốn nào (lần $barren/$MAX_BARREN_RESTARTS)"
  fi

  if [ "$barren" -ge "$MAX_BARREN_RESTARTS" ]; then
    log "⛔ dừng: $MAX_BARREN_RESTARTS lần khởi động lại liên tiếp không thêm được cuốn nào."
    log "   Còn $((TOTAL - covered)) cuốn. Cần người xem — keeper thoát."
    exit 1
  fi

  # Back off further after each barren restart so a broken setup does not spin.
  wait_for=$((BACKOFF_BASE * (1 << (barren - 1))))
  [ "$wait_for" -gt "$BACKOFF_MAX" ] && wait_for="$BACKOFF_MAX"
  [ "$barren" -eq 0 ] && wait_for="$BACKOFF_BASE"
  log "khởi động lại sau ${wait_for}s..."
  sleep "$wait_for"

  log "→ khởi động driver"
  start_driver
  sleep 30
  driver_running && log "   ✓ driver đang chạy" || log "   ⚠ driver không lên được"
done

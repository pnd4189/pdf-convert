#!/usr/bin/env bash
# batch_resume_namphai.sh — resume the Nam-phái batch safely.
#
# Interim driver: carries the logic proven over 62 converted files in
# /tmp/pdf_convert_v5.sh, with the three P1 defects fixed, until the plan in
# plans/260802-2114-pdf-convert-batch-mode-hardening/ lands `run-folder.sh --batch`.
#
# Differences from v5 that matter:
#   1. is_converted() matches by DOCUMENT NUMBER (^\d{3}), not by slugified stem.
#      v5's stem match only recognised 13 of the 62 finished files because
#      Vietnamese diacritics slugify differently from the stored output names —
#      running v5 as-is would re-convert 49 files and burn quota for nothing.
#   2. cleanup only stops units owned by this run. v5 used `pkill -f
#      batch_supervisor`, which kills any user's supervisor (P1-2).
#   3. post-processing runs under a cgroup cap and the venv python that pins
#      PyMuPDF, instead of uncapped system python3 (P1-1).
#   4. a cooldown between files keeps the request rate close to interactive use.
set -uo pipefail

SOURCE_DIR="${PDF_BATCH_SOURCE:-/home/dung/ANTIGRAVITY/Nam phái (chưa convert)}"
OUTPUT_DIR="${PDF_OUTPUT_DIR:-/home/dung/ANTIGRAVITY/SÁCH CONVERT/Tử vi Nam phái (Tam hợp phái)}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
LOG_FILE="${PDF_BATCH_LOG:-/home/dung/ANTIGRAVITY/pdf_convert_namphai.log}"
MAX_PAGES="${PDF_BATCH_MAX_PAGES:-250}"
COOLDOWN="${PDF_BATCH_COOLDOWN:-30}"
BACKOFF="${PDF_BATCH_BACKOFF:-900}"

PYTHON="$HOME/.claude/skills/.venv/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

export PDF_SOFT_QA_POLICY="${PDF_SOFT_QA_POLICY:-allow-with-warning}"
export PDF_MODEL="${PDF_MODEL:-gemini-3.1-pro-high}"
export PDF_OUTPUT_DIR="$OUTPUT_DIR"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

SPLIT_DIR="$XDG_RUNTIME_DIR/pdf-split-work"

log() { echo "[$(date '+%F %H:%M:%S')] $*" | tee -a "$LOG_FILE" >&2; }

[ -d "$SOURCE_DIR" ] || { log "❌ không thấy source: $SOURCE_DIR"; exit 2; }
mkdir -p "$OUTPUT_DIR" "$SPLIT_DIR"

# Stop only what this user's batch left behind.  Never `pkill` by process name:
# that reaches into other owners' supervisors (P1-2).
cleanup_own_units() {
  local unit
  while read -r unit; do
    [ -n "$unit" ] && systemctl --user stop "$unit" 2>/dev/null
  done < <(systemctl --user list-units 'pdfc*' --no-legend --all 2>/dev/null | awk '{print $1}')
  systemctl --user reset-failed 2>/dev/null || true
}

# Document number is the stable identity across splits, diacritics, and the
# job_id in output filenames.  Every source file is named "NNN - title.pdf".
doc_number() { printf '%s' "$1" | grep -oE '^[0-9]{3}' || true; }

is_converted() {
  local num="$1"
  [ -n "$num" ] || return 1
  ls "$OUTPUT_DIR"/${num}*.json 2>/dev/null \
    | grep -v -e provenance -e quality | head -1 | grep -q .
}

get_pages() {
  local pdf="$1" pages
  pages=$(pdfinfo "$pdf" 2>/dev/null | awk '/^Pages:/{print $2}')
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(pdfinfo -upw "" "$pdf" 2>/dev/null | awk '/^Pages:/{print $2}')
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(qpdf --show-npages "$pdf" 2>/dev/null)
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=$(grep -ac "/Type[[:space:]]*/Page[^s]" "$pdf" 2>/dev/null)
  [[ "$pages" =~ ^[0-9]+$ ]] || pages=0
  printf '%s' "$pages"
}

# One conversion attempt.  Exit code 75 signals "quota/rate limited, back off".
convert_one() {
  local pdf="$1" label="$2" rc
  log "   → convert: $label"
  cleanup_own_units
  bash "$REPO_DIR/run-folder.sh" --file "$pdf" >>"$LOG_FILE" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then
    log "   ✅ xong: $label"
    return 0
  fi
  if tail -40 "$LOG_FILE" | grep -qiE "quota|rate.?limit|429|resource_exhausted"; then
    log "   ⏳ quota/rate limit ở: $label"
    return 75
  fi
  log "   ❌ fail (rc=$rc): $label"
  return 1
}

log "=========================================="
log " Nam phái resume | model=$PDF_MODEL | cooldown=${COOLDOWN}s"
log " out: $OUTPUT_DIR"
log "=========================================="

mapfile -t FILES < <(cd "$SOURCE_DIR" && for f in *.pdf; do
  [ -f "$f" ] && printf '%s|%s\n' "$(stat -c%s "$f")" "$f"
done | sort -t'|' -k1 -n | cut -d'|' -f2-)

total=${#FILES[@]}
idx=0; ok=0; skip=0; fail=0; backoffs=0

for fname in "${FILES[@]}"; do
  idx=$((idx + 1))
  num="$(doc_number "$fname")"

  if is_converted "$num"; then
    skip=$((skip + 1))
    continue
  fi

  src="$SOURCE_DIR/$fname"
  pages=$(get_pages "$src")
  mb=$(( $(stat -c%s "$src") / 1048576 ))
  log ""
  log ">>> [$idx/$total] $fname (${pages}p, ${mb}MB)"

  if [ "$pages" -le 0 ]; then
    log "   ⏭ bỏ qua: không đọc được số trang (PDF mã hoá/hỏng)"
    skip=$((skip + 1))
    continue
  fi

  attempt_file() {   # retries one target with quota backoff
    local target="$1" label="$2" tries=0 rc
    while [ "$tries" -lt 3 ]; do
      convert_one "$target" "$label"; rc=$?
      [ "$rc" -eq 75 ] || return "$rc"
      tries=$((tries + 1)); backoffs=$((backoffs + 1))
      log "   ⏳ nghỉ ${BACKOFF}s rồi thử lại ($tries/3)"
      sleep "$BACKOFF"
    done
    log "   ❌ vẫn bị giới hạn sau 3 lần: $label"
    return 1
  }

  if [ "$pages" -le "$MAX_PAGES" ]; then
    if attempt_file "$src" "$fname"; then ok=$((ok + 1)); else fail=$((fail + 1)); fi
  else
    # Split to stay under SESSION_LAUNCHES_PER_FILE=256 (one agy session per slice).
    parts=$(( (pages + MAX_PAGES - 1) / MAX_PAGES ))
    span=$(( (pages + parts - 1) / parts ))
    stem=$(printf '%s' "${fname%.pdf}" | sed 's/[^a-zA-Z0-9_-]/_/g')
    log "   ✂ tách ${pages}p → $parts phần (~${span}p)"
    part_ok=1
    for i in $(seq 1 "$parts"); do
      start=$(( (i - 1) * span + 1 )); end=$(( i * span ))
      [ "$end" -gt "$pages" ] && end="$pages"
      part="$SPLIT_DIR/${stem}_part${i}.pdf"
      gs -dBATCH -dNOPAUSE -dQUIET -sDEVICE=pdfwrite \
         -dFirstPage="$start" -dLastPage="$end" \
         -sOutputFile="$part" -f "$src" 2>/dev/null
      [ -f "$part" ] || { log "   ❌ tách phần $i thất bại"; part_ok=0; break; }
      log "   phần $i/$parts: trang $start-$end"
      attempt_file "$part" "$fname part$i/$parts" || part_ok=0
      rm -f "$part"
      [ "$part_ok" -eq 1 ] || break
      sleep "$COOLDOWN"
    done
    if [ "$part_ok" -eq 1 ]; then ok=$((ok + 1)); else fail=$((fail + 1)); fi
  fi

  cleanup_own_units
  done_n=$(ls "$OUTPUT_DIR"/*.json 2>/dev/null | grep -v -e provenance -e quality | wc -l)
  log ">>> tiến độ: $idx/$total | ok=$ok skip=$skip fail=$fail | output=$done_n"
  sleep "$COOLDOWN"
done

rm -rf "${SPLIT_DIR:?}"/* 2>/dev/null
log ""
log "=========================================="
log " KẾT THÚC | ok=$ok skip=$skip fail=$fail backoff=$backoffs"
log " output hiện có: $(ls "$OUTPUT_DIR"/*.json 2>/dev/null | grep -v -e provenance -e quality | wc -l)"
log "=========================================="

#!/usr/bin/env bash
# Local helper entry point for pdf-convert v4.0 (status, dry-run plan, and checkpoint prune).
# All AI vision/OCR conversion runs 100% natively inside interactive `agy` via `/pdf-convert`
# on the user's Google AI Pro / Ultra quota pool — zero external APIs and zero headless `agy -p`.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPERVISOR="$REPO_DIR/skill/pdf-convert/scripts/batch_supervisor.py"
AGY_CLI="$REPO_DIR/skill/pdf-convert/scripts/agy_batch_cli.py"
PYTHON="${PDF_PYTHON:-$HOME/.claude/skills/.venv/bin/python3}"

if [ ! -x "$PYTHON" ]; then
  echo "pdf-convert: required Python interpreter is unavailable: $PYTHON" >&2
  exit 2
fi

usage() {
  cat >&2 <<EOF
Usage (local deterministic utilities — zero AI/API calls):
  $0 status [--state-root DIR] [--json]
  $0 plan (--folder <dir> | --file <file.pdf>) --output-dir <out> [--state-root DIR] [--max-pages-per-part 200] [--recursive] [--order size-asc|name] [--dry-run]
  $0 prune [--state-root PATH] [--older-than SECONDS] [--max-bytes BYTES] [--dry-run] [--yes]

For full OCR/ADE conversion (single large PDF or 50-100 book folder), run `/pdf-convert`
directly inside an interactive `agy` terminal session (uses your Google AI Pro/Ultra quota pool;
external APIs and headless `agy -p` are permanently disabled).
EOF
  exit 2
}

case "${1:-}" in
  status)
    shift
    [ -f "$AGY_CLI" ] || { echo "pdf-convert: agy_batch_cli.py not installed yet" >&2; exit 2; }
    exec "$PYTHON" "$AGY_CLI" status "$@"
    ;;
  plan)
    shift
    [ -f "$AGY_CLI" ] || { echo "pdf-convert: agy_batch_cli.py not installed yet" >&2; exit 2; }
    exec "$PYTHON" "$AGY_CLI" plan "$@"
    ;;
  prune)
    shift
    [ -n "${XDG_RUNTIME_DIR:-}" ] || {
      echo "pdf-convert: XDG_RUNTIME_DIR is required; refusing shared /tmp fallback" >&2
      exit 2
    }
    prune_args=(--prune)
    dry_run=0
    confirmed=0
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --state-root)
          [ "$#" -ge 2 ] || usage
          PDF_STATE_ROOT="$2"
          export PDF_STATE_ROOT
          shift 2
          ;;
        --older-than|--max-bytes)
          [ "$#" -ge 2 ] || usage
          prune_args+=("$1" "$2")
          shift 2
          ;;
        --dry-run) dry_run=1; prune_args+=("$1"); shift ;;
        --yes) confirmed=1; prune_args+=("$1"); shift ;;
        *) usage ;;
      esac
    done
    if [ "$dry_run" = 0 ] && [ "$confirmed" = 0 ]; then
      echo "pdf-convert: prune requires --yes unless --dry-run is used" >&2
      exit 2
    fi
    PDF_CONVERT_INVOCATION_CWD="$PWD" "$PYTHON" "$SUPERVISOR" "${prune_args[@]}" --preflight
    PDF_CONVERT_INVOCATION_CWD="$PWD" "$PYTHON" "$SUPERVISOR" "${prune_args[@]}" --launch
    exit $?
    ;;
  batch|--folder|--file)
    echo "pdf-convert: headless external-API and agy -p conversion are permanently disabled." >&2
    echo "Run \`/pdf-convert --folder <dir> --output <out>\` inside an interactive \`agy\` session instead." >&2
    exit 2
    ;;
  *)
    usage
    ;;
esac

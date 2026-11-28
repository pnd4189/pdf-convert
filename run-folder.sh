#!/usr/bin/env bash
# Start the PDF supervisor through the verified transient-service backend only.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPERVISOR="$REPO_DIR/skill/pdf-convert/scripts/batch_supervisor.py"
PYTHON="${PDF_PYTHON:-$HOME/.claude/skills/.venv/bin/python3}"

if [ ! -x "$PYTHON" ]; then
  echo "pdf-convert: required Python interpreter is unavailable: $PYTHON" >&2
  exit 2
fi
if [ ! -f "$SUPERVISOR" ]; then
  echo "pdf-convert: missing supervisor: $SUPERVISOR" >&2
  exit 2
fi

usage() {
  echo "Usage: $0 <folder> | --folder <folder> | --file <file.pdf> [--fail-fast] [--dry-run]" >&2
  echo "       $0 prune [--state-root PATH] [--older-than SECONDS] [--max-bytes BYTES] [--dry-run] [--yes]" >&2
  echo "Requires a private XDG_RUNTIME_DIR and a working systemd user manager." >&2
  echo "Vision stage runs via local vertex-gate (http://127.0.0.1:8795) inside bounded cgroups." >&2
  exit 2
}

# M3 fix: require XDG_RUNTIME_DIR uniformly across BOTH prune and conversion modes.
[ -n "${XDG_RUNTIME_DIR:-}" ] || {
  echo "pdf-convert: XDG_RUNTIME_DIR is required; refusing shared /tmp fallback" >&2
  exit 2
}

if [ "${1:-}" = "prune" ]; then
  shift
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
fi

mode=""
target=""
fail_fast=""
dry_run=""
case "${1:-}" in
  --folder|--file)
    mode="$1"
    target="${2:-}"
    shift 2
    ;;
  -*|"") usage ;;
  *)
    mode="--folder"
    target="$1"
    shift
    ;;
esac
[ -n "$target" ] || usage

while [ "$#" -gt 0 ]; do
  case "$1" in
    --fail-fast) fail_fast="$1"; shift ;;
    --dry-run) dry_run="$1"; shift ;;
    *) usage ;;
  esac
done

if [ "$mode" = "--folder" ] && [ ! -d "$target" ]; then
  echo "pdf-convert: not a folder: $target" >&2
  exit 2
fi
# M3 fix: require an actual dot before 'pdf' so an extensionless file named 'pdf' is rejected.
if [ "$mode" = "--file" ] && { [ ! -f "$target" ] || [[ ! "${target,,}" == *.pdf ]]; }; then
  echo "pdf-convert: not a PDF file: $target" >&2
  exit 2
fi

launcher_args=("$mode" "$target")
[ -z "$fail_fast" ] || launcher_args+=("$fail_fast")
[ -z "$dry_run" ] || launcher_args+=("$dry_run")
PDF_CONVERT_INVOCATION_CWD="$PWD" "$PYTHON" "$SUPERVISOR" "${launcher_args[@]}" --preflight
PDF_CONVERT_INVOCATION_CWD="$PWD" "$PYTHON" "$SUPERVISOR" "${launcher_args[@]}" --launch

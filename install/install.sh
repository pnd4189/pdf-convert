#!/usr/bin/env bash
# install.sh — wire the unified /pdf-convert skill into the canonical global
# Antigravity CLI (agy) discovery root (~/.gemini/config/skills/pdf-convert)
# while keeping this repo as the single source of truth.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CANONICAL_SKILL="$REPO_ROOT/skill/pdf-convert"
GLOBAL_SKILL_LINK="${PDF_CONVERT_SKILL_LINK:-$HOME/.gemini/config/skills/pdf-convert}"
BACKUP_DIR="${PDF_CONVERT_BACKUP_DIR:-$HOME/.gemini/config/skills-backups}"
ANTIGRAVITY_WORKFLOW="${ANTIGRAVITY_WORKFLOW:-$HOME/ANTIGRAVITY/.agent/workflows/pdf-convert.md}"
VENV_PYTHON="${PDF_PYTHON:-$HOME/.claude/skills/.venv/bin/python3}"

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            sed -n '2,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "unknown arg: $arg" >&2; exit 2 ;;
    esac
done

link_replace() {
    local target="$1" link="$2"
    [[ -e "$target" ]] || { echo "ERROR: target missing: $target" >&2; exit 1; }
    mkdir -p "$(dirname "$link")"
    if [[ -L "$link" ]]; then
        local cur; cur="$(readlink -f "$link")"
        if [[ "$cur" == "$(readlink -f "$target")" ]]; then
            echo "  ok   $link"
            return
        fi
        rm "$link"
    elif [[ -e "$link" ]]; then
        # M2 fix: move backups OUTSIDE ~/.gemini/config/skills/ so agy never discovers duplicate skills.
        local ts; ts="$(date +%Y%m%d-%H%M%S)"
        mkdir -p "$BACKUP_DIR"
        local dest="$BACKUP_DIR/$(basename "$link").bak-${ts}"
        mv "$link" "$dest"
        echo "  backup ${link} -> ${dest}"
    fi
    ln -s "$target" "$link"
    echo "  link $link -> $target"
}

echo "[install] repo:       $REPO_ROOT"
echo "[install] skill src:  $CANONICAL_SKILL"
echo "[install] global agy: $GLOBAL_SKILL_LINK"

link_replace "$CANONICAL_SKILL" "$GLOBAL_SKILL_LINK"

# Keep legacy workflow unlinked (no verifiable agy pre-dispatch hook)
if [[ -L "$ANTIGRAVITY_WORKFLOW" ]]; then
    target_wf="$(readlink -f "$ANTIGRAVITY_WORKFLOW" 2>/dev/null || true)"
    if [[ "$target_wf" == "$(readlink -f "$CANONICAL_SKILL/pdf-convert.workflow.md")" ]]; then
        rm "$ANTIGRAVITY_WORKFLOW"
        echo "  unlink legacy workflow $ANTIGRAVITY_WORKFLOW"
    fi
fi

# M2 fix: verify required Python venv dependencies non-destructively.
if [[ -x "$VENV_PYTHON" ]]; then
    missing="$("$VENV_PYTHON" -c '
import importlib
mods = ["fitz", "pypdf", "cv2", "numpy", "PIL", "rapidocr_onnxruntime"]
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except Exception:
        bad.append(m)
print(" ".join(bad))
' 2>/dev/null || echo "check_failed")"
    if [[ -n "$missing" ]]; then
        echo "[install] WARNING: missing Python modules in $VENV_PYTHON: $missing" >&2
        echo "[install] Run: $VENV_PYTHON -m pip install -r \"$CANONICAL_SKILL/scripts/requirements.txt\"" >&2
    else
        echo "[install] venv ok:    $VENV_PYTHON (fitz, pypdf, cv2, numpy, PIL, rapidocr_onnxruntime)"
    fi
else
    echo "[install] WARNING: Python venv not found at $VENV_PYTHON" >&2
fi

echo "[install] done — invoke /pdf-convert in agy or run ./run-folder.sh status"

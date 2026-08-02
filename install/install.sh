#!/usr/bin/env bash
# install.sh — wire this repo into the Antigravity CLI (agy) runtime via symlinks
# so the repo stays the single source of truth (edit repo → runtime sees it).
#
# agy reads .agent/skills + .agent/workflows directly. We symlink the skill's
# SKILL.md and Python pipeline into the runtime. The /pdf-convert workflow is
# deliberately unlinked because the installed agy has no verifiable
# pre-dispatch registration API. Markdown is not a resource boundary.
#   <ANTIGRAVITY>/skills/pdf-vision-parser/scripts   → repo/skill/pdf-vision-parser/scripts/
#   <ANTIGRAVITY>/skills/pdf-vision-parser/SKILL.md   → repo/skill/pdf-vision-parser/SKILL.md
#   <ANTIGRAVITY>/workflows/pdf-convert.md            → unexposed
#
# (Google retired the Gemini CLI; its ~/.gemini wiring has been removed.)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ANTIGRAVITY_SCRIPTS="${ANTIGRAVITY_SCRIPTS:-$HOME/ANTIGRAVITY/.agent/skills/pdf-vision-parser/scripts}"
ANTIGRAVITY_WORKFLOW="${ANTIGRAVITY_WORKFLOW:-$HOME/ANTIGRAVITY/.agent/workflows/pdf-convert.md}"

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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
        local ts; ts="$(date +%Y%m%d-%H%M%S)"
        mv "$link" "${link}.bak-${ts}"
        echo "  backup ${link} → ${link}.bak-${ts}"
    fi
    ln -s "$target" "$link"
    echo "  link $link → $target"
}

repo_owned_workflow_link() {
    [[ -L "$ANTIGRAVITY_WORKFLOW" ]] || return 1
    [[ "$(readlink -f "$ANTIGRAVITY_WORKFLOW" 2>/dev/null || true)" == \
       "$(readlink -f "$REPO_ROOT/skill/pdf-vision-parser/pdf-convert.workflow.md")" ]]
}

unexpose_workflow() {
    if repo_owned_workflow_link; then
        rm "$ANTIGRAVITY_WORKFLOW"
        echo "  unlink $ANTIGRAVITY_WORKFLOW (no verified agy hook)"
    elif [[ -e "$ANTIGRAVITY_WORKFLOW" || -L "$ANTIGRAVITY_WORKFLOW" ]]; then
        echo "  keep foreign workflow untouched: $ANTIGRAVITY_WORKFLOW"
    else
        echo "  slash workflow not exposed: $ANTIGRAVITY_WORKFLOW"
    fi
}

echo "[install] repo:                $REPO_ROOT"
echo "[install] antigravity scripts: $ANTIGRAVITY_SCRIPTS"

link_replace "$REPO_ROOT/skill/pdf-vision-parser/scripts" "$ANTIGRAVITY_SCRIPTS"
# Keep SKILL.md single-sourced too — a divergent copy is what let the dead
# subprocess path resurface before.
link_replace "$REPO_ROOT/skill/pdf-vision-parser/SKILL.md" "$(dirname "$ANTIGRAVITY_SCRIPTS")/SKILL.md"
# The current agy CLI exposes no registration state that this installer can
# verify end-to-end. An executable returning zero is not proof of enforcement.
unexpose_workflow
echo "[install] /pdf-convert remains unexposed — use: bash $REPO_ROOT/run-folder.sh --file <pdf>"

echo "[install] done — safe folder command: bash $REPO_ROOT/run-folder.sh --folder <folder>"

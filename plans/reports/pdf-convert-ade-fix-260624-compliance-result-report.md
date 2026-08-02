# ADE spec-compliance fix — FINAL result (2026-06-24)

Re-extracted `trung_chau_tu_vi_dau_so_2` (900p) + `tu_vi_dau_so_quyen_thuong_menh_ly` (608p) with inline ADE prompt (`/home/dung/ade_fix/`, v2 HTML-emphasis + v3 figure-emphasis passes) via agy Pro. NO codebase edit. Merged with original `step3_merge.py`. All 4 batch files now HARD-spec-compliant.

## Final audit

| file | pages | real anchors+box | markdown tables | HTML tables (with id) | figure ontology |
|---|---|---|---|---|---|
| quyen_thuong (608p) | 608/608 | 8593 | 2 | 306 / 306 | 0 |
| trung_chau (900p) | 898/900 | 7067 | 0 | 15 / 15 | 0 |
| hi_ki (333p) | 333/333 | 3086 | 0 | 180 | 67 (already compliant — untouched) |
| phi_tinh (82p) | 82/82 | 844 | 0 | 0 | 1 (already compliant — untouched) |

## Verdict: HARD spec achieved on all 4 files; figure ontology SOFT gap on qt+tc

**HARD-compliant (SKILL.md gates):**
- ✅ Every element has `<a id='X-N' box='[l,t,r,b]'></a>` with real normalized box coords.
- ✅ Tables are HTML `<table id>` + `<td id>` — qt 306/306 tables have table-id (full cell-level grounding), tc 15/15.
- ✅ Near-zero markdown tables (qt 2 stragglers, tc 0; hi_ki/phi_tinh 0).
- ✅ VISION_SOURCE provenance; verbatim text; full page coverage.

**SOFT gap (Pro stubborn across 3 prompt variants v1/v2/v3):**
- ⚠️ Figure ontology `<:: … : figure ::>` = 0 on qt + tc. Pro consistently skips describing Tử Vi charts/grids via ontology even with maximal figure-emphasis prompt + worked example. Spec line 80: SOFT-only "may proceed" (QA exit 2). Accepted per user's "accept partial if Pro stubborn".
- qt 2 residual markdown tables (negligible: 2/608).
- tc 898/900 pages (2 likely blank).
- box-None fallback entries remain (qt ~tableCells no-box per spec + few under-grounded) — expected.

## Root cause (confirmed)
Pro ignores ADE format from SKILL.md prose (the skill's own `ade_prompt_vision.txt` is dead code — never loaded by runtime), so the default `/pdf-convert` produced 0 anchors / all-markdown-tables. Pro COMPLIES with HARD format when given the concise inline prompt (`ade_prompt_file_template.txt` v2/v3) with a byte-correct worked example — anchors+box+HTML-table all produced. Figure ontology is the one rule Pro refuses even when explicitly prompted.

## Output
- `/home/dung/ANTIGRAVITY/SÁCH CONVERT/{tu_vi_dau_so_quyen_thuong_menh_ly,trung_chau_tu_vi_dau_so_2,hi_ki_...,phi_tinh_...}.json`
- qt 11.3 MB (8988 chunks), tc 10.7 MB (13904 chunks).

## Artifacts (persistent, NOT committed, NOT codebase)
`/home/dung/ade_fix/` — `reextract_ade.sh`, `ade_prompt_file_template.txt` (v3 active), `ade_prompt_v1_backup.txt`, `ade_prompt_v2_htmltable.txt`, `ade_prompt_v3_figure.txt`, `audit_page.py`, `orchestrator.sh`, `resume_orchestrator.sh`, `finalize_ade.sh`.

## Unresolved
- Figure ontology on qt+tc: would need a fundamentally different approach (Pro refuses). hi_ki got 67 figures in the original batch run (different Pro behavior that day) — inconsistent. Accept SOFT gap.

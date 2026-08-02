# Pipeline Bug Fix Report

**Date**: 2026-05-12
**Scope**: pdf-vision-parser pipeline — resume capability + error handling + integration bugs

---

## Bugs Found (by 3 reviewers)

| # | Severity | Issue | Fixed? |
|---|----------|-------|--------|
| 1 | CRITICAL | Ephemeral temp dir (mktemp) — no resume capability | YES |
| 2 | CRITICAL | No page-level cache in step2 — always reprocesses all pages | YES |
| 3 | CRITICAL | sys.exit(1) kills pipeline on partial failure | YES |
| 4 | CRITICAL | QA loop is a no-op — never re-processes failed pages | YES |
| 5 | CRITICAL | step1_split.py hardcodes output dir — fast mode broken | YES |
| 6 | CRITICAL | step1_split uses wrong naming (0-indexed, no padding) | YES |
| 7 | IMPORTANT | step1.5 render failure silently swallowed (|| true) | YES |
| 8 | IMPORTANT | step2 thread pool crashes on non-RuntimeError exceptions | YES |
| 9 | IMPORTANT | Fast mode fake cache uses 0-indexed page_no | YES |
| 10 | IMPORTANT | EPUB: step1.5 may skip PNG for media pages | NOTED |
| 11 | IMPORTANT | File naming inconsistency (page_0001 vs page_1) | YES |
| 12 | IMPORTANT | Gemini CLI missing → wastes time retrying all pages | YES |
| 13 | IMPORTANT | step3 cleanup targets wrong directory | DEFERRED |
| 14 | MODERATE | LRU eviction uses atime (unreliable on Linux) | DEFERRED |
| 15 | MODERATE | QA grep-based CRITICAL counting fragile | MITIGATED |
| 16 | MODERATE | PPTX rendering produces blank white images | DEFERRED |

---

## Changes Made

### 1. auto_convert.sh
- **Deterministic workspace**: `/tmp/pdf_convert_${OUTPUT_NAME}` instead of `mktemp`
- **Conditional cleanup**: only delete temp dir on 100% success
- **Graceful step2**: `|| true` prevents pipeline death on partial failure
- **Fixed QA loop**: deletes bad pages → re-runs step2 (cached pages skipped)
- **Fast mode page_no**: `range(1, N+1)` — 1-indexed to match PNG naming
- **step1.5 error**: explicit warning instead of silent `|| true`

### 2. step2_gemini_refine.py
- **Page-level caching**: `_page_is_cached()` checks existing output before API call
- **No sys.exit(1)**: exits 0 even with partial failures
- **Retry loop**: 2 additional retries for failed pages
- **Broad exception handling**: catches all Exception in thread pool
- **Early gemini CLI check**: `_check_gemini_available()` fails fast

### 3. step1_split.py
- **Accept output dir**: reads argv[2] passed by auto_convert.sh
- **Correct naming**: 1-indexed, zero-padded (`0001.png` format)

### 4. step1_7_epub_route.py
- **Naming consistency**: `page_{page_no}.md` matches step2 convention

---

## Resume Flow (After Fix)

```
Run 1: 200 pages → pages 1-180 ok, 181-200 fail → temp dir preserved
Run 2: 200 pages → pages 1-180 CACHED (skipped), 181-200 re-processed → all ok
```

Time savings: ~90% on re-run (only failed pages hit Gemini API).

---

## Deferred Items

- step3_merge.py cleanup code (dead code removal — cosmetic)
- LRU atime → mtime migration (low impact, cache auto-rebuilds)
- PPTX blank rendering (needs LibreOffice integration — separate task)
- EPUB step1.5 vs step1.7 rendering race (needs architectural decision)

---

## Unresolved Questions

1. Should QA sweep have a "fix mode" or remain read-only + delete-for-retry?
2. What's the expected behavior for permanent errors (e.g., corrupt PDF page)?
3. Should temp dir have a TTL/auto-cleanup mechanism for long-lived workspaces?

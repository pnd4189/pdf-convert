# Code Review: State Management & Resume Capability

**Reviewer:** reviewer-1
**Date:** 2026-05-12
**Scope:** auto_convert.sh, step2_gemini_refine.py, cache_utils.py, step1.5_render_pages.py, step1_docling_parse.py
**LOC:** ~480 across 5 files

---

## Findings

### [CRITICAL] F-1: Ephemeral temp dir destroys all intermediate state between runs

**File:** `auto_convert.sh:49`
**Evidence:** `TEMP_BASE="$(mktemp -d /tmp/pdf_convert_XXXXXX)"` creates a new random directory every invocation. Line 54-61: `cleanup()` deletes `$TEMP_BASE` on exit unless `--keep-temp` is passed. This means:
- `temp_md/` (Gemini output per-page markdown) is destroyed after each run
- `temp_png/` (rendered page images) is destroyed after each run
- If step2 processes 180/200 pages then crashes, re-running starts from page 1 with a brand-new temp dir

**Impact:** The user's reported bug — "reprocesses ALL pages instead of just failed ones" — is directly caused by this. No page-level Gemini results survive between runs.

**Recommendation:** Use a deterministic workspace keyed by the cache hash:
```bash
WORKSPACE="${HOME}/.cache/pdf-convert/${CACHE_KEY}"
mkdir -p "${WORKSPACE}/temp_png" "${WORKSPACE}/temp_md"
```
Only create temp fallback when `CACHE_KEY` is unavailable (fast mode).

---

### [CRITICAL] F-2: step2 has zero page-level cache — always calls Gemini for every page

**File:** `step2_gemini_refine.py:131-135`
**Evidence:** The `_process_page` function (line 52-96) calls `call_gemini()` unconditionally. There is no check like:
```python
if (out_dir / f"page_{page_no}.md").exists():
    return page_no, "cached"
```
The `out_dir` is always `$TEMP_MD` from the ephemeral temp dir (F-1), so even if we added the check, the files would be gone on re-run.

**Impact:** A 200-page document costs ~200 Gemini API calls every run. A single failed page forces all 200 calls again.

**Recommendation:** Add page-level cache check before calling Gemini. Combined with F-1 fix (persistent workspace), this enables true resume:
```python
def _process_page(page, png_dir, out_dir, prompt_template, vision_template):
    page_no = page.get("page_no", 0)
    out_path = out_dir / f"page_{page_no}.md"
    if out_path.exists() and not out_path.read_text().startswith("<!-- GEMINI EXTRACTION FAILED"):
        return page_no, "cached"
    # ... existing Gemini call logic
```

---

### [IMPORTANT] F-3: QA sweep loop is a no-op — never re-processes failed pages

**File:** `auto_convert.sh:148-161`
**Evidence:** The QA retry loop calls `step2.75_qa_sweep.py` up to 3 times but never calls `step2_gemini_refine.py` in between. The QA script only reads and validates MD files (step2.75_qa_sweep.py line 54-55), it has no code path to fix them. The loop body is:
```bash
QA_RESULT=$("$PYTHON" "$SCRIPT_DIR/step2.75_qa_sweep.py" --md-dir "$TEMP_MD" 2>&1) || true
```
No `step2` re-invocation. If QA finds CRITICAL issues on attempt 1, attempts 2 and 3 will find the exact same issues (same files, unchanged content).

**Impact:** The QA retry loop wastes time re-checking identical files. It never actually fixes anything.

**Recommendation:** Either (a) add `step2_gemini_refine.py` re-invocation inside the loop for failed pages only, or (b) remove the loop and run QA once as a final report. Option (a) requires F-1 and F-2 fixes to be useful.

---

### [IMPORTANT] F-4: step1.5 PNG numbering uses sequential index, step2 expects Docling page_no

**File:** `step1.5_render_pages.py:26-27` vs `step2_gemini_refine.py:79`
**Evidence:** step1.5 renders PNGs as `f"{i+1:04d}.png"` where `i` is the 0-based enumerate index (line 27). step2 looks up PNGs as `f"{page_no:04d}.png"` where `page_no` comes from Docling's `doc.pages` keys (step1_docling_parse.py line 80-85). Docling page numbers are typically 1-based and sequential for simple PDFs, but for documents with deleted/inserted pages or EPUB chapters, Docling page_no values can be non-sequential. The PNG coverage check at step2 line 119-123 would detect this mismatch but only as a WARNING, not a hard stop.

**Impact:** For standard PDFs this works by coincidence (both are 1-based sequential). For EPUB or any document where Docling assigns non-sequential page numbers, step2 will look for PNGs that don't exist, fall back to `image_arg = None` (line 80), and Gemini receives no image — degrading extraction quality silently.

**Recommendation:** step1.5 should use the same page_no values from the Docling cache JSON instead of enumerate index:
```python
# step1.5_render_pages.py - _render_pdf
for i, img in enumerate(images):
    # Use Docling page_no from cache, not sequential index
    page_no = page_nos[i] if i < len(page_nos) else i + 1
    img.save(out_dir / f"{page_no:04d}.png", "PNG")
```

---

### [IMPORTANT] F-5: step2 writes failure marker then exits(1) — partial results lost on re-run

**File:** `step2_gemini_refine.py:91-96, 144-146`
**Evidence:** When a page fails, step2 writes a comment marker (`<!-- GEMINI EXTRACTION FAILED page N -->`) and appends to `failed[]`. After all pages, if any failed, it calls `sys.exit(1)`. The shell script has no error handling for step2's exit code (auto_convert.sh line 143 runs without `|| true` or error branching). With `set -euo pipefail` (line 10), the entire pipeline aborts. Since TEMP_BASE is cleaned on EXIT trap (line 54-61), all successfully processed pages are deleted.

**Impact:** A single page failure on page 199 of 200 destroys all 199 successful results. Combined with F-1/F-2, re-running processes all 200 pages again.

**Recommendation:** Don't `sys.exit(1)` from step2 on partial failure. Return the list of failed pages and let auto_convert.sh decide whether to retry just those pages or proceed with partial results.

---

### [MODERATE] F-6: Docling cache is persisted but Gemini cache is not — asymmetric state design

**File:** `cache_utils.py` vs `step2_gemini_refine.py`
**Evidence:** Step 0/1 use `cache_utils.py` with SHA-256 hashing, atomic writes, and LRU eviction (cache_utils.py lines 36-79). The Docling parse is correctly cached in `.cache/docling/{hash}_{version}.json`. But the much more expensive step2 (Gemini API calls) has zero persistent caching. This is an asymmetric design where the cheap operation (Docling parse, ~seconds) is cached but the expensive operation (Gemini API, ~minutes + cost) is not.

**Impact:** Redundant API costs. Docling cache means step1 is skipped on re-run, but step2 always reprocesses everything.

**Recommendation:** Extend the cache system to store per-page Gemini results alongside the Docling cache, or in a separate `.cache/gemini/` directory keyed by `(docling_hash, page_no)`.

---

### [MODERATE] F-7: cache_utils.py LRU eviction uses atime — unreliable on modern Linux

**File:** `cache_utils.py:71`
**Evidence:** `key=lambda p: p.stat().st_atime` relies on filesystem atime. Many Linux systems mount with `relatime` or `noatime`, making atime unreliable for LRU ordering. The eviction could delete recently-used entries instead of truly least-recently-used.

**Impact:** Cache entries may be evicted in wrong order. Low severity because the cache is rebuilt automatically on next run, but it causes unnecessary Docling re-parsing.

**Recommendation:** Track access time in a sidecar metadata file, or use mtime (updated on read via a touch) instead of atime.

---

### [MODERATE] F-8: Fast mode creates sequential page_no=0..N but step2 expects 1-based

**File:** `auto_convert.sh:136-141`
**Evidence:** Fast mode generates `pages = [{'page_no': i, ...} for i in range($PAGE_COUNT)]` — this produces page_no 0, 1, 2, ..., N-1. step1_split.py (not reviewed here) presumably renders PNGs as 0001.png, 0002.png, etc. step2 would look for `f"{page_no:04d}.png"` = `0000.png` for the first page, which doesn't exist.

**Impact:** Fast mode first page silently loses its image. Gemini processes page 0 without any visual input.

**Recommendation:** Change to `range(1, PAGE_COUNT + 1)` to match 1-based PNG naming convention.

---

## Edge Cases Found by Scout

1. **Concurrent writes to temp_md**: step2 uses ThreadPoolExecutor (3 workers) writing to the same `out_dir`. Each worker writes a different file (`page_{page_no}.md`), so no race condition on file content. However, `mkdir(parents=True, exist_ok=True)` at line 107 is called once before the pool — this is safe.

2. **EPUB routing writes to temp_base, not cache_dir**: step1_7_epub_route.py writes `epub_media_cache.json` to `$TEMP_BASE` (line 58), which is ephemeral. On re-run, this file is gone, so EPUB routing re-classifies every time — benign but wasteful.

3. **step1.5 `|| true` swallows render failures**: auto_convert.sh line 103 appends `|| true` to step1.5, meaning a complete render failure (no PNGs produced) silently continues. step2 then processes pages with no images.

---

## Positive Observations

- Docling cache layer (cache_utils.py) is well-designed: SHA-256 content hashing, atomic writes, corrupt-file detection, LRU eviction
- ThreadPoolExecutor in step2 with concurrency cap (3) is appropriate for rate-limited API
- `--keep-temp` flag exists as a manual workaround for preserving intermediate state
- Sparse page detection with vision prompt fallback is a good optimization

---

## Recommended Actions (Priority Order)

1. **[CRITICAL]** Replace `mktemp` with deterministic workspace keyed by cache hash (F-1)
2. **[CRITICAL]** Add page-level Gemini result cache check in step2 (F-2)
3. **[IMPORTANT]** Fix step1.5 to use Docling page_no for PNG naming (F-4)
4. **[IMPORTANT]** Make QA retry loop actually re-process failed pages or remove the loop (F-3)
5. **[IMPORTANT]** Don't abort pipeline on partial step2 failure — preserve successful results (F-5)
6. **[MODERATE]** Extend cache system to persist Gemini results (F-6)
7. **[MODERATE]** Fix fast mode page_no to be 1-based (F-8)
8. **[MODERATE]** Replace atime-based LRU with mtime or sidecar metadata (F-7)

---

## Unresolved Questions

1. Should the QA sweep have a "fix mode" that calls Gemini to re-process flagged pages, or should it remain read-only?
2. What is the expected behavior when some pages fail — produce partial output or refuse to output?
3. Is `step1_split.py` (fast mode) using 0-based or 1-based PNG naming? (Not reviewed, assumed 1-based based on step1.5 pattern.)

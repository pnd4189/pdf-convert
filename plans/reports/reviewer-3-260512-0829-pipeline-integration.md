# Pipeline Integration & Data Flow Review

**Reviewer**: reviewer-3
**Date**: 2026-05-12
**Scope**: auto_convert.sh, step3_merge.py, step1.5_render_pages.py, step1_docling_parse.py, step1_7_epub_route.py
**Focus**: Integration bugs, page numbering consistency, cleanup paths, edge cases

---

## [CRITICAL] step1_split.py (fast mode) writes PNGs to wrong directory -- auto_convert.sh passes $TEMP_PNG but it's ignored

**Evidence**: `step1_split.py:27` hardcodes `out_dir = os.path.join(os.getcwd(), ".agents", "temp", "temp_pages")`. auto_convert.sh:97 calls `"$PYTHON" "$SCRIPT_DIR/step1_split.py" "$INPUT_FILE" "$TEMP_PNG"` passing `$TEMP_PNG` as argv[2] but step1_split only reads argv[1] (pdf_path). The $TEMP_PNG argument is silently discarded. PNGs land in `.agents/temp/temp_pages/` (under CWD), not in the `mktemp` directory. Step2 then looks for PNGs in $TEMP_PNG (the mktemp dir) and finds none.

**Impact**: Fast mode is completely broken. step2_gemini_refine.py:79 looks for `{page_no:04d}.png` in empty $TEMP_PNG dir, gets no images, sends Gemini text-only prompts without vision data.

**Fix**: Update step1_split.py to accept output dir as argv[2], or refactor to use the passed dir.

---

## [CRITICAL] Fast mode page numbering mismatch: step1_split uses `page_{i}.png` but step2 expects `{page_no:04d}.png`

**Evidence**: step1_split.py:33 saves as `page_0.png`, `page_1.png` (0-indexed, no zero-pad). step2_gemini_refine.py:79 looks for `f"{page_no:04d}.png"` (e.g., `0000.png`). These naming conventions never match. Even if the directory issue above were fixed, step2 would find zero PNG files because filenames don't match the glob pattern.

**Impact**: In fast mode, step2 never finds PNG images. Every page is processed text-only by Gemini, losing all visual context.

**Fix**: Either align step1_split naming to `{i:04d}.png`, or have step2 use the same naming as step1_split.

---

## [CRITICAL] step3_merge.py cleanup (lines 239-242) never fires when called from auto_convert.sh

**Evidence**: step3_merge.py:170 defaults `md_dir` to `.agents/temp/temp_md` (relative path under CWD). auto_convert.sh:170-173 always passes `--md-dir "$TEMP_MD"` (the mktemp path). Since `args.md_dir` is always set, the condition at line 241 (`not args.md_dir`) is always False when called from auto_convert.sh. The cleanup block targeting `.agents/temp/` is dead code in this path.

**Impact**: No functional impact on the mktemp temp files (they're cleaned by bash trap). But the `.agents/temp/` directory from step1_split.py (see CRITICAL above) is never cleaned either, accumulating orphaned PNGs across runs.

**Fix**: Remove dead cleanup code or repurpose to clean the actual temp dir passed via --md-dir.

---

## [IMPORTANT] step1.5_render_pages.py silently swallows failure via `|| true` in auto_convert.sh:103

**Evidence**: auto_convert.sh:103 runs `"$PYTHON" "$SCRIPT_DIR/step1.5_render_pages.py" ... || true`. If render fails (e.g., pdf2image missing, OOM), the error is suppressed and the pipeline continues with an empty TEMP_PNG. step2 then runs with no PNGs, producing degraded Gemini-only output with no visual grounding.

**Impact**: Silent quality degradation. User gets output with no bbox grounding data and no visual verification, but no error is reported.

**Fix**: Remove `|| true` and add explicit error handling: if step1.5 exits non-zero and format is PDF, abort or at minimum warn loudly.

---

## [IMPORTANT] Fast mode fake cache JSON uses 0-indexed page_no but step1.5 and step2 use 1-indexed

**Evidence**: auto_convert.sh:138 creates `page_no: i` for `i in range(PAGE_COUNT)` (0, 1, 2...). But step1.5_render_pages.py:27 saves PNGs as `f"{i+1:04d}.png"` (1-indexed: 0001, 0002...). Docling also uses 1-based page numbering (step1_docling_parse.py:63: `page_range=(start_page + 1, end_page + 1)`). The fake cache uses 0-indexed page_no values, creating an off-by-one mismatch.

**Impact**: In fast mode, step2 looks for `0000.png` (from page_no=0) but the closest file would be `page_0.png` (different name pattern entirely, see CRITICAL above). Even if naming were fixed, 0-indexed page_no vs 1-indexed PNG files would cause all pages to miss their images.

**Fix**: Use `page_no: i+1` in the fake cache JSON to match docling convention.

---

## [IMPORTANT] step1_7_epub_route.py:56 does shallow copy -- mutation of media_cache leaks back to cache_data

**Evidence**: `media_cache = dict(cache_data)` creates a shallow copy. `media_cache["pages"] = media_pages` replaces the pages list, so the assignment itself is safe. However, if `media_pages` contains references to the same page dicts still referenced by `text_pages`, any downstream mutation of those dicts would corrupt both paths.

**Current risk**: Low -- `build_docling_markdown_for_page` only reads page dicts, doesn't mutate them. But it's fragile.

**Fix**: Use `import copy; media_cache = copy.deepcopy(cache_data)` or at minimum `media_cache["pages"] = [dict(p) for p in media_pages]`.

---

## [IMPORTANT] EPUB fast-path: text-only pages skip step2 but step1.5 may also skip PNG rendering

**Evidence**: step1.5_render_pages.py:82-87 returns early with a `.skip` marker if format is EPUB and `_has_figures()` returns False. But the EPUB route (step1.7) runs AFTER step1.5. If the EPUB has some media pages, step1.5 might skip ALL rendering (because `_has_figures` checks ALL pages), but step1.7 still routes media pages to step2 which needs PNGs.

**Flow**: step1.5 checks cache → no figures → `.skip` marker. Step1.7 then finds media pages (using a different classification method: checking element types vs HTML tags). Step2 reads `.skip` and sets `image_arg = None` for ALL pages including media pages.

**Impact**: Media-bearing EPUB pages processed by Gemini without their visual content, losing figure/table/image extraction quality.

**Fix**: step1.5 should only skip rendering if ALL pages are text-only AND epub_router confirms no media pages. Or run step1.5 after step1.7 with the filtered cache.

---

## [MODERATE] step1_docling_parse.py batch streaming: page numbering may have gaps or duplicates

**Evidence**: step1_docling_parse.py:175-179 batches `range(0, page_count, BATCH_SIZE)` with 0-indexed start. Each batch calls `_convert_batch(input_path, start, end)` which calls docling with `page_range=(start+1, end+1)` (1-indexed). Docling's `page_range` is inclusive on both ends. The `end` calculation at line 176 is `min(start + BATCH_SIZE - 1, page_count - 1)`, so for a 5-page PDF: batch covers pages 0-3 (docling pages 1-4), next would be 4-4 (docling page 5). This appears correct for contiguous coverage.

**However**: The returned page dicts contain `page_no` values set by docling (typically 1-indexed). `_extract_all_pages` at line 99 returns `_page_to_dict(doc, pno)` for each pno from `_get_page_nos(doc)`. These pno values come from docling's internal numbering. If docling's page numbering doesn't start at 1 (e.g., for a mid-document page range), the page_no values in the output won't match expectations of downstream steps that assume sequential numbering.

**Impact**: For most PDFs, no issue. For PDFs with non-standard page numbering or custom page labels, page_no values may be unexpected, causing PNG filename mismatches in step2.

**Fix**: Add explicit assertion or re-numbering after batch merge: verify page_no values are sequential and contiguous.

---

## [MODERATE] step3_merge.py page_num() parser breaks on filenames with extra underscores or digits

**Evidence**: step3_merge.py:124-125: `int(fname.replace("page_", "").replace(".md", ""))`. This assumes filenames exactly match `page_NNN.md`. If a file were named `page_1_backup.md` or `page_001_v2.md`, the function would return wrong values or throw ValueError.

**Current risk**: Low -- the pipeline generates controlled filenames (`page_{page_no}.md` from step2 and step1.7). But there's no validation that the md_dir only contains expected files.

**Fix**: Use regex extraction: `int(re.match(r"page_(\d+)", fname).group(1))`.

---

## [MODERATE] step1.5_render_pages.py PPTX rendering produces blank white images

**Evidence**: step1.5_render_pages.py:47-51 creates `Image.new("RGB", (...), color=(255,255,255))` -- literally blank white rectangles. The comment says "Save placeholder PNG (white slide) -- Gemini will use it for layout." This means Gemini receives no actual visual content from PPTX slides, only layout dimensions via the white image.

**Impact**: Gemini vision analysis on PPTX gets no actual slide content -- only text/tables from Docling data. Visual elements like charts, diagrams, styled text are lost.

**Fix**: Use LibreOffice headless (`libreoffice --headless --convert-to png`) or python-pptx slide export for actual rendering.

---

## [MODERATE] auto_convert.sh:81-83 cache check parsing fragile -- breaks on unexpected stderr

**Evidence**: CACHE_RESULT captures only stdout from step0_cache_check.py, but lines 81-83 pipe the entire output through `python3 -c`. If step0 prints any extra lines to stdout (debug, warnings), the JSON parse will fail. The `set -euo pipefail` at line 10 means any parse failure aborts the entire pipeline.

**Fix**: Use `jq` or ensure step0 only outputs exactly one JSON line to stdout, with all diagnostics on stderr.

---

## Positive Observations

1. Atomic JSON write via `cache_utils.py:atomic_write_json` (tmp + rename) prevents corrupt cache reads
2. LRU eviction with 5GB cap prevents unbounded disk growth from cache
3. Docling version included in cache key ensures auto-invalidation on library upgrade
4. step2 ThreadPoolExecutor with MAX_CONCURRENT=3 respects API rate limits
5. Gemini failure fallback writes empty marker for QA sweep to catch

---

## Unresolved Questions

1. What happens when step1_split.py is called from auto_convert.sh fast mode AND from a direct CLI invocation? The hardcoded `.agents/temp/temp_pages` path creates different behavior depending on entry point.
2. EPUB with mixed text/media chapters: if step1.5 skips rendering due to _has_figures() returning False but epub_router finds media pages, is there a scenario where this race is user-visible in the current code?
3. Is PPTX blank-white rendering intentional (MVP) or an oversight?

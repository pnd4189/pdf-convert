# Error Handling & Graceful Degradation Review

**Reviewer**: reviewer-2
**Date**: 2026-05-12
**Scope**: auto_convert.sh, step2_gemini_refine.py, step2.75_qa_sweep.py, lib/gemini_client.py

---

## Findings

### [CRITICAL] F1: step2 sys.exit(1) kills pipeline on partial failure

**Evidence**: `step2_gemini_refine.py:144-146`
```python
if failed:
    print(f"[step2] FAILED pages: {sorted(failed)}", file=sys.stderr)
    sys.exit(1)
```
When any single page fails Gemini processing (after 3 retries in `gemini_client.py`), step2 exits with code 1. Combined with `set -euo pipefail` in `auto_convert.sh:10`, this terminates the entire pipeline. All successfully processed pages (potentially hundreds) are discarded.

**Impact**: A single transient Gemini rate-limit error on page 47 of a 200-page document wastes all prior work. The failed page already gets a marker file (`<!-- GEMINI EXTRACTION FAILED page N -->` at line 95) written to disk — the data to continue exists, but the pipeline never reaches it.

**Recommendation**: Change step2 to exit 0 and report failed pages via stdout JSON. Let the caller (auto_convert.sh) decide whether to proceed. The failed-page markers are already written, so downstream steps can handle them.

---

### [CRITICAL] F2: QA sweep loop is a guaranteed no-op

**Evidence**: `auto_convert.sh:147-161`
```bash
QA_ATTEMPTS=0
QA_MAX=3
while [[ $QA_ATTEMPTS -lt $QA_MAX ]]; do
    QA_RESULT=$("$PYTHON" "$SCRIPT_DIR/step2.75_qa_sweep.py" --md-dir "$TEMP_MD" 2>&1) || true
    ...
    QA_ATTEMPTS=$((QA_ATTEMPTS + 1))
    ...
done
```

The loop runs `step2.75_qa_sweep.py` up to 3 times. But `step2.75_qa_sweep.py` is a read-only checker — it only *detects* issues, never *fixes* them. There is no fix step between iterations. The same broken markdown will produce the same CRITICAL count on every iteration. This is a guaranteed waste of 3 subprocess spawns.

**Evidence of read-only nature**: `step2.75_qa_sweep.py` has zero write calls. It only reads files (`open(..., "r")`) and prints diagnostics. No file is ever modified.

**Additional issue**: The `|| true` on line 151 swallows the QA tool's exit code, so even if QA reports critical issues, the pipeline continues silently. This means QA is both ineffective (can't fix) and non-blocking (can't stop the pipeline).

**Recommendation**: Either (a) make QA a single-pass gate that blocks on critical issues, with a separate repair tool invoked between retries, or (b) remove the loop entirely and make QA advisory-only (single pass, log warnings, proceed).

---

### [CRITICAL] F3: set -euo pipefail + sys.exit(1) = cascading failure with no diagnostics

**Evidence**: `auto_convert.sh:10` + `step2_gemini_refine.py:146`

`set -euo pipefail` means any unhandled non-zero exit from any command in the script immediately terminates the script. Combined with step2's `sys.exit(1)`, the pipeline dies at the shell level with no cleanup beyond the `trap cleanup EXIT` (which only removes temp dirs).

**Impact**: No structured error report is produced. The user sees a generic bash exit, not "pages 47, 89, 152 failed Gemini extraction." The `failed` list printed to stderr (line 145) is the only diagnostic, but stderr may not be captured depending on how auto_convert.sh is invoked.

**Recommendation**: Step2 should output a structured JSON result to stdout with `{status, total, ok, failed: [...]}` and exit 0. auto_convert.sh should parse this and log a clear summary.

---

### [IMPORTANT] F4: step1.5 render failure silently swallowed

**Evidence**: `auto_convert.sh:103`
```bash
"$PYTHON" "$SCRIPT_DIR/step1.5_render_pages.py" "$CACHE_JSON_PATH" "$TEMP_PNG" "$INPUT_FILE" || true
```

If rendering fails (missing pdf2image/poppler, corrupt PDF, OOM), the `|| true` suppresses the error. Step2 then runs with missing PNGs. Step2 does warn about missing PNGs (line 122-123), but proceeds to call Gemini without images, producing degraded output (text-only extraction on pages that need vision).

**Impact**: Pipeline produces silently degraded output without images. User may not notice until reviewing final JSON.

**Recommendation**: Remove `|| true`. If rendering fails, either fail fast or explicitly switch to text-only mode with a clear warning. Do not silently degrade.

---

### [IMPORTANT] F5: Gemini client raises RuntimeError on all failure modes

**Evidence**: `lib/gemini_client.py:57-58,63`
```python
except FileNotFoundError:
    raise RuntimeError("gemini CLI not found — ensure it is installed and in PATH")
...
raise RuntimeError(f"gemini call failed after {MAX_RETRIES} attempts")
```

`call_gemini` raises a single `RuntimeError` for all failure cases. Step2's `_process_page` (line 91) catches `RuntimeError` and treats all cases identically: write failure marker, mark page as failed. This means a permanent infrastructure error (CLI not installed) is treated the same as a transient rate-limit error — all pages will be attempted, all will fail, all will get retried 3 times each.

**Impact**: When gemini CLI is not installed, the pipeline will attempt every page (3 retries each, with 2s/5s/10s backoff) before failing all. For a 200-page document: 200 pages * 3 retries * (timeout + backoff) = hours of guaranteed failures.

**Recommendation**: Distinguish permanent vs transient errors. On `FileNotFoundError` (CLI missing), fail immediately at step2 startup with a clear message. Only retry on transient errors.

---

### [IMPORTANT] F6: ThreadPoolExecutor exception not caught in as_completed loop

**Evidence**: `step2_gemini_refine.py:136-139`
```python
for future in as_completed(futures):
    page_no, status = future.result()
```

If `_process_page` raises an exception *other than* `RuntimeError` (e.g., `OSError` from `write_text` on a full disk, `KeyError` from malformed cache JSON), the `future.result()` call will re-raise it, unhandled, crashing the thread pool loop. The partial results from completed pages are lost.

**Impact**: Non-RuntimeError exceptions bypass the graceful "write marker, mark failed" path and cause an unhandled crash.

**Recommendation**: Wrap `future.result()` in a broad `except Exception` handler that logs the error and appends to `failed`.

---

### [MODERATE] F7: QA sweep grep-based CRITICAL counting is fragile

**Evidence**: `auto_convert.sh:152`
```bash
CRITICAL_COUNT=$(echo "$QA_RESULT" | grep -c "CRITICAL" || echo "0")
```

This counts the string "CRITICAL" in the combined stdout+stderr of the QA script. The QA tool itself prints decorative output like `CÓ {critical} LỖI CRITICAL` (line 110-112). If QA finds 2 issues, the grep matches both the per-issue `[CRITICAL]` lines AND the summary line, potentially counting 3 instead of 2. This makes the loop iteration logic unreliable.

**Impact**: QA loop may believe there are more issues than exist, but since the loop is a no-op anyway (F2), this is a secondary concern.

**Recommendation**: If the QA loop is kept, parse the exit code instead of grepping output. Or have QA output a machine-readable summary line.

---

### [MODERATE] F8: No retry mechanism for individual failed pages

**Evidence**: `step2_gemini_refine.py:130-146`

Pages that fail are collected and reported, but there is no mechanism to retry just the failed pages. The only retry happens inside `call_gemini` (3 attempts per page), but if all 3 fail, the page is permanently failed. For a pipeline processing hundreds of pages, having a page-level retry at the orchestrator level (after a brief cooldown) could recover from transient rate-limit bursts.

**Impact**: Single transient failures on individual pages require full re-run of the pipeline.

**Recommendation**: Add a second-pass retry loop in step2 that re-attempts failed pages with higher backoff before giving up.

---

### [MODERATE] F9: step2.75 QA exits with sys.exit(1) on CRITICAL issues

**Evidence**: `step2.75_qa_sweep.py:113`
```python
sys.exit(1)
```

When CRITICAL issues are found, QA exits with code 1. In the current auto_convert.sh, this is masked by `|| true`. But if someone runs `step2.75_qa_sweep.py` directly (it has `__main__` and argparse), it will exit 1. This makes it unsuitable for use in CI or other automated pipelines without the `|| true` guard.

**Recommendation**: Consider exit code semantics — exit 0 with summary output, and let callers decide how to handle CRITICAL findings.

---

## Summary

| ID | Severity | File | Issue |
|----|----------|------|-------|
| F1 | CRITICAL | step2:146 | sys.exit(1) wastes all successful page work |
| F2 | CRITICAL | auto_convert:147-161 | QA loop is read-only no-op, retries never fix anything |
| F3 | CRITICAL | auto_convert:10 + step2:146 | Cascading shell failure with no structured diagnostics |
| F4 | IMPORTANT | auto_convert:103 | step1.5 render failure silently swallowed, degraded output |
| F5 | IMPORTANT | gemini_client:57-58 | Permanent vs transient errors retried identically |
| F6 | IMPORTANT | step2:137 | Non-RuntimeError exceptions crash thread pool, lose partial results |
| F7 | MODERATE | auto_convert:152 | Grep-based CRITICAL counting unreliable |
| F8 | MODERATE | step2:130-146 | No page-level retry at orchestrator level |
| F9 | MODERATE | step2.75:113 | QA exit code 1 makes direct use fragile |

---

## Unresolved Questions

1. What is the intended behavior when some pages fail? Should the pipeline produce partial output (skip failed pages) or fail entirely? Current behavior is fail entirely, but the failure marker pattern suggests partial output was considered.
2. Is the QA sweep ever intended to be more than a checker? The loop structure implies a fix step was planned but never implemented.
3. Is there a resume-from-failure mechanism in any other script that consumes the failure markers step2 writes?

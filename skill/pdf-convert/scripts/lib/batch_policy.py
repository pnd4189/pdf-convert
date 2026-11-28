"""Pure, bounded policy calculations for supervised PDF batches."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Iterable, Iterator, Sequence


class PolicyError(ValueError):
    """Raised before a process is launched when a policy cannot be met."""


CONTEXT_PROMPT_BYTES = 64 * 1024
CONTEXT_PNG_BYTES = 32 * 1024 * 1024
CONTEXT_OUTPUT_BYTES = 32 * 1024 * 1024
CONTEXT_TOKENS = 64_000
PIXELS_PER_PAGE = 20_000_000
PIXELS_PER_SLICE = 40_000_000
LARGE_FILE_BYTES = 200_000_000
SESSION_LAUNCHES_PER_SLICE = 3
SESSION_LAUNCHES_PER_FILE = 256
SESSION_LAUNCHES_PER_BATCH = 10_000
# Four pages is the largest safe slice.  This cap bounds metadata, resume, and
# merge ledgers before a page profile can be selected.
MAX_METADATA_PAGES = SESSION_LAUNCHES_PER_FILE * 4
FILE_RUNTIME_SECONDS = 6 * 60 * 60
BATCH_RUNTIME_SECONDS = 72 * 60 * 60
MODEL_LOG_BYTES = 16 * 1024 * 1024
AGY_STATE_BYTES = 256 * 1024 * 1024
AGY_STATE_FILES = 256
SLICE_OUTPUT_BYTES = 32 * 1024 * 1024
PAGE_MARKDOWN_BYTES = 8 * 1024 * 1024
FINAL_OUTPUT_BYTES = 512 * 1024 * 1024
# The ADE JSON repeats page text in several sections. Keep merge input below
# half the final-file ceiling so expansion cannot turn a valid page store into
# an oversized or memory-heavy merge attempt.
MERGE_INPUT_BYTES = FINAL_OUTPUT_BYTES // 2
MERGE_ELEMENTS = 1_000_000
RECOVERY_RESERVE_BYTES = 5 * 1024**3
FAILED_JOB_RECOVERY_BYTES = 2 * 1024**3
RETAINED_STATE_QUOTA_BYTES = 20 * 1024**3


@dataclass(frozen=True)
class SliceRange:
    slice_id: str
    source_start: int
    source_end: int
    page_id_start: int
    page_id_end: int


@dataclass(frozen=True)
class RenderProfile:
    dpi: int
    pages_per_slice: int
    pixels_per_page: int
    pixels_per_slice: int
    reason: str


@dataclass(frozen=True)
class ContextBudget:
    prompt_bytes: int
    png_bytes: int
    output_bytes: int
    token_estimate: int | None


def page_id(source_page: int) -> int:
    if source_page < 1:
        raise PolicyError(f"source page must be 1-based and positive: {source_page}")
    return source_page - 1


def iter_slices(page_count: int, pages_per_slice: int) -> Iterator[SliceRange]:
    if page_count < 0 or pages_per_slice < 1:
        raise PolicyError("page_count must be non-negative and pages_per_slice must be positive")
    for start in range(1, page_count + 1, pages_per_slice):
        end = min(page_count, start + pages_per_slice - 1)
        number = (start - 1) // pages_per_slice + 1
        yield SliceRange(f"slice-{number:05d}", start, end, start - 1, end - 1)


def plan_slices(page_count: int, file_bytes: int, *, extreme: bool = False) -> list[SliceRange]:
    if file_bytes > LARGE_FILE_BYTES or extreme:
        size = 1
    elif file_bytes > 50_000_000 or page_count > 200:
        size = 2
    else:
        size = 4
    return list(iter_slices(page_count, size))


def _pixels(width: float, height: float, dpi: int) -> int:
    if width <= 0 or height <= 0:
        raise PolicyError("PDF page dimensions must be positive")
    return math.ceil(width * dpi / 72.0) * math.ceil(height * dpi / 72.0)


def choose_render_profile(file_bytes: int, width: float, height: float, *, pages_per_slice: int | None = None,
                          page_limit: int = PIXELS_PER_PAGE, slice_limit: int = PIXELS_PER_SLICE) -> RenderProfile:
    large = file_bytes > LARGE_FILE_BYTES
    dpi = 200 if large else 300
    reason = "large-file baseline" if large else "normal baseline"
    page_pixels = _pixels(width, height, dpi)
    if page_pixels > page_limit:
        dpi = 150
        reason = "150-DPI emergency fallback"
        page_pixels = _pixels(width, height, dpi)
    if page_pixels > page_limit:
        raise PolicyError(f"one page exceeds pixel budget even at 150 DPI: {page_pixels} > {page_limit}")
    count = pages_per_slice or (1 if large else 4)
    count = max(1, min(count, slice_limit // max(page_pixels, 1)))
    slice_pixels = page_pixels * count
    if slice_pixels > slice_limit:
        count = max(1, slice_limit // page_pixels)
        slice_pixels = page_pixels * count
    return RenderProfile(dpi, count, page_pixels, slice_pixels, reason)


def estimate_context_budget(prompt: str | bytes, png_bytes: int, output_bytes: int,
                            token_estimate: int | None = None) -> ContextBudget:
    prompt_size = len(prompt.encode("utf-8")) if isinstance(prompt, str) else len(prompt)
    budget = ContextBudget(prompt_size, png_bytes, output_bytes, token_estimate)
    if prompt_size > CONTEXT_PROMPT_BYTES:
        raise PolicyError(f"prompt exceeds {CONTEXT_PROMPT_BYTES} bytes")
    if png_bytes > CONTEXT_PNG_BYTES:
        raise PolicyError(f"encoded PNGs exceed {CONTEXT_PNG_BYTES} bytes")
    if output_bytes > CONTEXT_OUTPUT_BYTES:
        raise PolicyError(f"slice output exceeds {CONTEXT_OUTPUT_BYTES} bytes")
    if token_estimate is not None and token_estimate > CONTEXT_TOKENS:
        raise PolicyError(f"visual context exceeds {CONTEXT_TOKENS} tokens")
    return budget


def policy_fingerprint(**values: object) -> str:
    payload = {"version": 1, "defaults": {"prompt": CONTEXT_PROMPT_BYTES, "png": CONTEXT_PNG_BYTES,
                                               "output": CONTEXT_OUTPUT_BYTES, "tokens": CONTEXT_TOKENS}, **values}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()

"""Folder-batch completion manifest, keyed on verified page coverage.

The supervisor decides "already converted?" from the output filename, which
embeds a job_id derived from the source path, device, inode and digest. That is
correct for a single file but wrong for a folder batch:

1. **Splits.** A book past the per-file session ceiling is cut into parts under
   a scratch directory; each part is a separate job with its own job_id, so
   nothing in the output names ties them back to the source book. Ghostscript is
   also not byte-deterministic, so a re-split produces a different job_id again.
2. **Renames and re-slugging.** Vietnamese titles slugify differently depending
   on the driver, so matching on a slugified stem is unreliable — measured on
   the live corpus, stem matching recognised 13 of 62 finished documents.

Counting output *files* is not enough either, and this is not hypothetical: the
driver that produced the first 62 documents fell back to merging whatever pages
existed when the pipeline failed, then logged success. 22 of those 62 are short —
one book kept 4 pages of 86 — yet each had the file count its splitter expected.
File presence proves a merge ran, not that the book was read.

So completion here means: the pages recorded across a document's outputs cover
the source PDF. Anything less stays incomplete and gets converted again.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .atomic_state import StateError, read_json

MANIFEST_NAME = "batch-manifest.json"
MANIFEST_VERSION = 2
MAX_ENTRIES = 10_000
MAX_MANIFEST_BYTES = 8 * 1024 * 1024

# Merged output legitimately drops fully blank pages, so demand near-coverage
# rather than an exact match. The observed truncations were 2%-95% short; the
# widest legitimate gap seen in a good conversion was under 2%.
COVERAGE_FLOOR = 0.95

_DOC_NUMBER_RE = re.compile(r"^(\d{3})(?!\d)")
_OUTPUT_SUFFIXES = (".provenance.json", ".quality.json", ".ade_v2.json", ".ade_v1.json")


class ManifestError(ValueError):
    """Raised when a manifest is malformed or a completion cannot be trusted."""


def document_number(source_name: str) -> str | None:
    """Return the leading three-digit catalogue number, if the name carries one.

    Source files are named ``NNN - title.pdf``. The number survives splitting,
    diacritic re-slugging, and the job_id suffix, which makes it the only stable
    identity available without reading the PDF.
    """
    match = _DOC_NUMBER_RE.match(source_name.strip())
    return match.group(1) if match else None


def manifest_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / MANIFEST_NAME


def is_conversion_output(name: str) -> bool:
    """True for content JSON, false for provenance/quality sidecars."""
    return name.endswith(".json") and not name.endswith(_OUTPUT_SUFFIXES)


def output_page_count(path: str | Path) -> int:
    """Pages actually present in one conversion output (LandingAI Gen2 or Gen1). 0 if unreadable."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        for key in ("page_count", "total_pages"):
            total = metadata.get(key)
            if isinstance(total, int) and total >= 0:
                return total
    structure = payload.get("structure")
    if isinstance(structure, dict) and isinstance(structure.get("children"), list):
        return len(structure["children"])
    split = payload.get("split_level")
    return len(split) if isinstance(split, list) else 0


def covered_pages(output_dir: str | Path, outputs: list[str]) -> int:
    """Total pages across a document's outputs, as stored on disk."""
    directory = Path(output_dir)
    return sum(output_page_count(directory / name) for name in outputs)


def coverage_ok(pages_present: int, source_pages: int) -> bool:
    if source_pages <= 0:
        return False
    return pages_present >= int(source_pages * COVERAGE_FLOOR)


def _write(path: Path, value: dict[str, Any]) -> None:
    """Write the manifest without touching the parent directory's mode.

    ``atomic_state.write_json_atomic`` chmods the parent to 0700 because it is
    built for a private state root. The manifest may sit beside user-owned
    libraries, so it must not change how those directories are shared.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    if len(payload.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ManifestError("batch manifest exceeds its byte bound")
    temp.write_text(payload, encoding="utf-8")
    temp.replace(path)


def load(state_dir: str | Path) -> dict[str, Any]:
    """Read the manifest. A corrupt file raises ManifestError so callers can
    quarantine it — silently returning empty would re-convert the whole batch."""
    path = manifest_path(state_dir)
    if not path.exists():
        return {"version": MANIFEST_VERSION, "documents": {}}
    try:
        value = read_json(path, max_bytes=MAX_MANIFEST_BYTES)
    except (StateError, OSError, ValueError) as error:
        raise ManifestError(f"batch manifest unreadable ({path}): {error}") from error
    if not isinstance(value, dict) or value.get("version") != MANIFEST_VERSION:
        raise ManifestError(f"unusable batch manifest version: {path}")
    documents = value.get("documents")
    if not isinstance(documents, dict):
        raise ManifestError(f"batch manifest has no documents map: {path}")
    return {"version": MANIFEST_VERSION, "documents": documents}


def quarantine(state_dir: str | Path) -> Path | None:
    """Move a corrupt manifest aside so the next run can rebuild it."""
    path = manifest_path(state_dir)
    if not path.exists():
        return None
    spoiled = path.with_name(f"{MANIFEST_NAME}.corrupt-{int(time.time())}")
    path.replace(spoiled)
    return spoiled


def is_complete(state_dir: str | Path, output_dir: str | Path, doc_number: str,
                source_sha256: str, source_pages: int) -> bool:
    """True only when this exact source was recorded AND its pages are on disk.

    Re-verifies coverage on every call rather than trusting the recorded flag:
    an output can be deleted, truncated, or replaced between runs.
    """
    if not doc_number:
        return False
    entry = load(state_dir)["documents"].get(doc_number)
    if not isinstance(entry, dict) or entry.get("status") != "complete":
        return False
    if entry.get("source_sha256") != source_sha256:
        return False
    outputs = entry.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return False
    directory = Path(output_dir)
    if not all(isinstance(name, str) and (directory / name).is_file() for name in outputs):
        return False
    return coverage_ok(covered_pages(directory, outputs), source_pages)


def record(state_dir: str | Path, output_dir: str | Path, doc_number: str, *,
           source_basename: str, source_sha256: str, source_pages: int,
           outputs: list[str], parts: int = 1) -> None:
    """Record a document as complete, refusing anything short of full coverage."""
    if not doc_number:
        raise ManifestError("document number is required to record completion")
    if not outputs:
        raise ManifestError("refusing to record a completion with no outputs")
    if any(Path(name).name != name for name in outputs):
        raise ManifestError("output names must be plain filenames")
    directory = Path(output_dir)
    missing = [name for name in outputs if not (directory / name).is_file()]
    if missing:
        raise ManifestError(f"outputs missing on disk: {', '.join(missing[:3])}")
    present = covered_pages(directory, outputs)
    if not coverage_ok(present, source_pages):
        raise ManifestError(
            f"document {doc_number} covers {present}/{source_pages} pages — "
            "refusing to record a truncated conversion as complete"
        )
    state = load(state_dir)
    documents = state["documents"]
    if doc_number not in documents and len(documents) >= MAX_ENTRIES:
        raise ManifestError(f"batch manifest exceeds {MAX_ENTRIES} documents")
    documents[doc_number] = {
        "status": "complete",
        "source_basename": source_basename,
        "source_sha256": source_sha256,
        "source_pages": source_pages,
        "pages_present": present,
        "outputs": sorted(outputs),
        "parts": parts,
        "completed_at": time.time(),
    }
    _write(manifest_path(state_dir), state)


def find_outputs(output_dir: str | Path, doc_number: str) -> list[str]:
    """Conversion outputs whose filename starts with this document number."""
    return sorted(path.name for path in Path(output_dir).glob(f"{doc_number}*.json")
                  if is_conversion_output(path.name))


def adopt_existing_outputs(state_dir: str | Path, output_dir: str | Path,
                           doc_number: str, *, source_basename: str,
                           source_sha256: str, source_pages: int) -> bool:
    """Adopt outputs converted before the manifest existed — only if complete.

    The first 62 Nam-phái documents predate this manifest. Adopting them avoids
    re-converting work that is genuinely done, but 22 of them are truncated, so
    adoption is gated on the same coverage check as a fresh conversion.
    """
    outputs = find_outputs(output_dir, doc_number)
    if not outputs:
        return False
    try:
        record(state_dir, output_dir, doc_number, source_basename=source_basename,
               source_sha256=source_sha256, source_pages=source_pages,
               outputs=outputs, parts=len(outputs))
    except ManifestError:
        return False
    return True

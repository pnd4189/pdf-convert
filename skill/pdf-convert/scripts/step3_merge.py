#!/usr/bin/env python3
"""
step3_merge.py — Single-Pass Streaming ADE Merge, Grounding Map & LandingAI v1/v2 Export
"""

import argparse
import codecs
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from lib.ade_grounding import (
    bind_chunk_lines_and_snap,
    bind_html_table_cells,
    box_list_to_dict,
    build_landingai_v2_export,
    parse_normalized_box,
    parse_ontology_block,
)
from lib.ade_stream_contract import validate_ade_stream
from lib.batch_policy import MAX_METADATA_PAGES, MERGE_ELEMENTS, MERGE_INPUT_BYTES

# ── Regex Patterns ───────────────────────────────────────────────────────
ANCHOR_PARSE_RE = re.compile(
    r"""<a\s+id\s*=\s*['"]([^'"]+)['"]\s*(?:box\s*=\s*['"]([^'"]+)['"])?\s*(?:>\s*</?a\s*/?>|/>)""",
    re.IGNORECASE,
)
CLEAN_ANCHOR_RE = re.compile(
    r"(<a\s+id\s*=\s*['\"][^'\"]+['\"])(?:\s+box\s*=\s*['\"][^'\"]+['\"])?\s*(?:>\s*</?a\s*/?>|/>)",
    re.IGNORECASE,
)
SIMPLE_ANCHOR_RE = re.compile(
    r"<a\s+id\s*=\s*['\"]([^'\"]+)['\"]\s*>\s*</a>",
    re.IGNORECASE,
)

# Whitespace-preceded id matching prevents data-id="..." from matching.
TABLE_ID_RE = re.compile(r"<table(?=[\s/>])[^>]*\s+id\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)
TD_ID_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*\s+id\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)
BLANK_PAGE_RE = re.compile(r"<!--\s*TRANG TRỐNG\s*-\s*ĐÃ XÁC MINH\s*-->")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
VISION_SOURCE_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:\s*(.*?)(?:\s+sha256=([0-9a-fA-F]{64}))?\s*-->\s*",
    re.IGNORECASE,
)
HEADING_RE = re.compile(r"^\s*(#{1,6}\s|<h[1-6][ >])", re.IGNORECASE)
CANONICAL_PAGE_RE = re.compile(r"^page_(0|[1-9]\d*)\.md$")
MAX_PAGE_MARKDOWN_BYTES = 8 * 1024 * 1024


def detect_type(content: str) -> str:
    """Classify a chunk under LandingAI Expanded Ontology (supports suffix & prefix syntax)."""
    stripped = content.strip()
    if not stripped:
        return "chunkText"
    if "<table" in stripped.lower():
        return "chunkTable"

    parsed = parse_ontology_block(stripped)
    if parsed:
        entity_type = parsed[0]
        if entity_type == "scan_code":
            return "chunkScanCode"
        if entity_type == "diagram":
            return "chunkFigure"
        return f"chunk{entity_type.capitalize()}"

    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    if lines and HEADING_RE.match(lines[0]) and len(lines) <= 3:
        return "chunkHeading"
    return "chunkText"


def parse_box(box_str: str):
    """Parse normalized '[left, top, right, bottom]' via the shared QA/Merge box contract."""
    return box_list_to_dict(parse_normalized_box(box_str))


def _box_dict_to_list(box: dict | None) -> list[float] | None:
    if not box or not isinstance(box, dict):
        return None
    vals = [box.get("left"), box.get("top"), box.get("right"), box.get("bottom")]
    if any(v is None for v in vals):
        return None
    return [float(v) for v in vals]


def _is_truly_blank(raw_md: str) -> bool:
    if not BLANK_PAGE_RE.search(raw_md):
        return False
    return not HTML_COMMENT_RE.sub("", raw_md).strip()


def process_page(
    pnum: int,
    raw_md: str,
    grounding_map: dict,
    scaffold: dict | None = None,
    png_path: str | Path | None = None,
):
    """Extract boxes, clean Markdown, attach CV cell/line grounding, and split into chunks."""
    if _is_truly_blank(raw_md):
        return [], ""

    # 1. Extract normalized coordinates from every anchor tag.
    for match in ANCHOR_PARSE_RE.finditer(raw_md):
        a_id = match.group(1)
        a_box = match.group(2)
        if a_id in grounding_map:
            raise ValueError(f"duplicate grounding ID on page {pnum}: {a_id}")
        grounding_map[a_id] = {
            "page": pnum,
            "type": "chunkText",
            "box": parse_box(a_box) if a_box else None,
        }

    # 2. Strip box='...' and normalize malformed self-closing anchors (`<a/>`) in public Markdown.
    clean_md = CLEAN_ANCHOR_RE.sub(r"\1></a>", raw_md)

    # 3. Split chunks using clean anchors.
    chunks = []
    anchors = list(SIMPLE_ANCHOR_RE.finditer(clean_md))

    if not anchors:
        content = clean_md.strip()
        if content:
            fallback_id = f"{pnum}-1"
            c_type = detect_type(content)
            if fallback_id in grounding_map:
                raise ValueError(f"duplicate grounding ID on page {pnum}: {fallback_id}")
            chunks.append({"chunk_id": fallback_id, "page_number": pnum, "type": c_type, "content": content})
            grounding_map[fallback_id] = {"page": pnum, "type": c_type, "box": None}
            if c_type == "chunkTable":
                _, table_entries = bind_html_table_cells(content, None, scaffold, fallback_id, pnum, png_path=png_path)
                for tid, tentry in table_entries.items():
                    if tid not in grounding_map:
                        grounding_map[tid] = tentry
        for m in TABLE_ID_RE.finditer(raw_md):
            grounding_map.setdefault(m.group(1), {"page": pnum, "type": "table"})
        for m in TD_ID_RE.finditer(raw_md):
            grounding_map.setdefault(m.group(1), {"page": pnum, "type": "tableCell"})
        return chunks, clean_md

    # H3 fix: preserve any non-whitespace leading content before the first <a id> tag.
    leading = clean_md[:anchors[0].start()].strip()
    if leading:
        lead_id = f"{pnum}-lead"
        lead_type = detect_type(leading)
        if lead_id not in grounding_map:
            chunks.append({"chunk_id": lead_id, "page_number": pnum, "type": lead_type, "content": leading})
            grounding_map[lead_id] = {"page": pnum, "type": lead_type, "box": None}

    for idx, match in enumerate(anchors):
        a_id = match.group(1)
        start = match.end()
        end = anchors[idx + 1].start() if idx + 1 < len(anchors) else len(clean_md)
        content = clean_md[start:end].strip()
        if not content:
            continue

        c_type = detect_type(content)
        chunks.append({"chunk_id": a_id, "page_number": pnum, "type": c_type, "content": content})

        if a_id in grounding_map:
            grounding_map[a_id]["type"] = c_type
            cur_box = _box_dict_to_list(grounding_map[a_id].get("box"))
            if c_type == "chunkTable":
                resolved_tbl_box, table_entries = bind_html_table_cells(
                    content, cur_box, scaffold, a_id, pnum, png_path=png_path
                )
                if resolved_tbl_box and not cur_box:
                    grounding_map[a_id]["box"] = box_list_to_dict(resolved_tbl_box)
                for tid, tentry in table_entries.items():
                    if tid not in grounding_map:
                        grounding_map[tid] = tentry
            elif scaffold is not None:
                snapped_box, atomic = bind_chunk_lines_and_snap(content, cur_box, c_type, scaffold)
                if snapped_box:
                    grounding_map[a_id]["box"] = box_list_to_dict(snapped_box)
                if atomic:
                    grounding_map[a_id]["atomic_grounding"] = atomic

    # 4. Backfill any table/cell IDs not bound above.
    for m in TABLE_ID_RE.finditer(raw_md):
        a_id = m.group(1)
        if a_id not in grounding_map:
            grounding_map[a_id] = {"page": pnum, "type": "table"}
    for m in TD_ID_RE.finditer(raw_md):
        a_id = m.group(1)
        if a_id not in grounding_map:
            grounding_map[a_id] = {"page": pnum, "type": "tableCell"}

    return chunks, clean_md


def page_num(fname: str) -> int:
    match = CANONICAL_PAGE_RE.fullmatch(fname)
    if not match:
        raise ValueError(f"non-canonical page filename: {fname}")
    return int(match.group(1))


def _load_docling_index(docling_cache_path: str | None) -> dict[int, str]:
    """Index the first Docling element once, avoiding a page-by-anchor scan."""
    index: dict[int, str] = {}
    if not docling_cache_path or not os.path.exists(docling_cache_path):
        return index
    cache_path = Path(docling_cache_path)
    cache = _load_bounded_json(cache_path, 64 * 1024 * 1024, "Docling cache")
    pages = cache.get("pages", [])
    if not isinstance(pages, list) or len(pages) > MAX_METADATA_PAGES:
        raise ValueError("Docling cache page ledger exceeds its bound")
    for page in pages:
        page_no = int(page.get("page_no", 0))
        if page.get("elements"):
            index[page_no] = f"docling-{page_no}-0"
    return index


def _build_grounding_map(grounding: dict, docling_index: dict[int, str]) -> dict:
    """Build grounding_map with LandingAI box/bbox, cell position, and atomic_grounding."""
    gmap = {}
    for anchor_id, entry in grounding.items():
        box = entry.get("box")
        bbox_list = entry.get("bbox")
        if bbox_list is None and box and isinstance(box, dict):
            bbox_list = [box.get("left"), box.get("top"), box.get("right"), box.get("bottom")]
        if box is None and bbox_list and len(bbox_list) == 4:
            box = {"left": bbox_list[0], "top": bbox_list[1], "right": bbox_list[2], "bottom": bbox_list[3]}

        item: dict = {
            "page": entry.get("page", 0),
            "type": entry.get("type", "chunkText"),
            "bbox": bbox_list,
        }
        if box and isinstance(box, dict):
            item["box"] = box
        if isinstance(entry.get("position"), dict):
            item["position"] = entry["position"]
        if isinstance(entry.get("atomic_grounding"), list) and entry["atomic_grounding"]:
            item["atomic_grounding"] = entry["atomic_grounding"]
        match = docling_index.get(entry.get("page", 0))
        if match:
            item["docling_element_id"] = match
        gmap[anchor_id] = item
    return gmap


def _build_render_index(manifest: dict) -> dict[int, dict]:
    """Load render_manifest.json at most ONCE and index by zero-based page_id (H1 fix)."""
    pages = manifest.get("rendered_pages", [])
    if not isinstance(pages, list) or len(pages) > MAX_METADATA_PAGES:
        raise ValueError("rendered page binding ledger exceeds its bound")
    path = manifest.get("render_manifest")
    if path:
        render_manifest = Path(str(path))
        value = _load_bounded_json(render_manifest, 8 * 1024 * 1024, "render manifest")
        pages = value.get("rendered_pages", pages)
        if not isinstance(pages, list) or len(pages) > MAX_METADATA_PAGES:
            raise ValueError("rendered page binding ledger exceeds its bound")
    index: dict[int, dict] = {}
    for page in pages:
        if isinstance(page, dict) and page.get("page_id") is not None:
            index[int(page["page_id"])] = page
    return index


def _load_page_scaffold(
    page_id: int,
    manifest: dict,
    scaffold_dir: Path | None,
    render_index: dict[int, dict],
) -> dict | None:
    """Load bounded per-page CV layout scaffold if available."""
    candidates: list[Path] = []
    if scaffold_dir is not None:
        candidates.append(scaffold_dir / f"page_{page_id}.scaffold.json")
    manifest_scaf_dir = manifest.get("scaffold_dir")
    if manifest_scaf_dir:
        candidates.append(Path(str(manifest_scaf_dir)) / f"page_{page_id}.scaffold.json")
    binding = render_index.get(page_id)
    if binding and binding.get("scaffold_path"):
        candidates.append(Path(str(binding["scaffold_path"])))
    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink():
            try:
                return _load_bounded_json(candidate, 8 * 1024 * 1024, "CV scaffold")
            except ValueError:
                return None
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_bounded_text(path: Path, limit: int) -> str:
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"file exceeds its {limit}-byte bound: {path}")
    return raw.decode("utf-8")


def _load_bounded_json(path: Path, limit: int, label: str) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"{label} is unsafe or exceeds its byte bound")
    try:
        value = json.loads(_read_bounded_text(path, limit))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is invalid: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{label} is not an object")
    return value


def _load_manifest(path: str | None) -> dict:
    if not path:
        return {}
    return _load_bounded_json(Path(path), 64 * 1024 * 1024, "merge manifest")


def _page_files(md_dir: Path, manifest: dict) -> list[Path]:
    files = []
    total_bytes = 0
    for path in md_dir.iterdir():
        if path.suffix != ".md":
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("page set contains a symlink or non-regular entry")
        size = path.stat().st_size
        if size > MAX_PAGE_MARKDOWN_BYTES:
            raise ValueError(f"page exceeds the {MAX_PAGE_MARKDOWN_BYTES}-byte merge cap: {path.name}")
        total_bytes += size
        if total_bytes > MERGE_INPUT_BYTES:
            raise ValueError(f"page store exceeds the {MERGE_INPUT_BYTES}-byte merge input cap")
        files.append(path)
        if len(files) > MAX_METADATA_PAGES:
            raise ValueError(f"page set exceeds the {MAX_METADATA_PAGES}-page merge bound")
    if not files:
        raise ValueError("no page markdown files found")
    aliases = [path.name for path in files if not CANONICAL_PAGE_RE.fullmatch(path.name)]
    if aliases:
        raise ValueError(f"non-canonical page filenames: {', '.join(sorted(aliases)[:5])}")
    files.sort(key=lambda path: page_num(path.name))
    expected_source_pages = {int(page) for page in manifest.get("pages", []) if str(page).isdigit()}
    if expected_source_pages:
        actual_source_pages = {page_num(path.name) + 1 for path in files}
        if actual_source_pages != expected_source_pages:
            raise ValueError("markdown files do not match the manifest's exact page set")
    return files


def _read_page(path: Path, manifest: dict, render_index: dict[int, dict]) -> tuple[int, str]:
    page_id = page_num(path.name)
    if path.stat().st_size > MAX_PAGE_MARKDOWN_BYTES:
        raise ValueError(f"page {page_id} exceeds the {MAX_PAGE_MARKDOWN_BYTES}-byte merge cap")
    raw = _read_bounded_text(path, MAX_PAGE_MARKDOWN_BYTES)
    marker = VISION_SOURCE_RE.search(raw)
    safe_pdf = bool(manifest.get("pdf_vision_only") or manifest.get("mode") == "safe_pdf_metadata_only")
    if safe_pdf:
        expected = render_index.get(page_id)
        if not expected or not marker:
            raise ValueError(f"page {page_id} is missing its exact render binding")
        expected_path = Path(str(expected.get("png_path", expected.get("png_name", ""))))
        actual_path = Path(marker.group(1).strip())
        expected_hash = str(expected.get("png_sha256", "")).lower()
        if (not expected_path.is_absolute() or not actual_path.is_absolute()
                or actual_path.resolve(strict=False) != expected_path.resolve(strict=False)
                or marker.group(2) is None
                or marker.group(2).lower() != expected_hash):
            raise ValueError(f"page {page_id} VISION_SOURCE does not match its rendered PNG/hash")
    return page_id, VISION_SOURCE_RE.sub("", raw)


def _stage_json_temp(directory: Path, prefix: str, payload: dict) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".part", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as destination:
            json.dump(payload, destination, ensure_ascii=False, separators=(",", ":"))
            destination.flush()
            os.fsync(destination.fileno())
        return Path(tmp_name)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _copy_file_stream(src_path: Path, destination) -> None:
    with src_path.open("rb") as src:
        while True:
            buf = src.read(1024 * 1024)
            if not buf:
                break
            destination.write(buf)


def _validate_json_syntax(path: Path) -> None:
    """Validate JSON grammar incrementally without loading a large artifact."""
    number_re = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")
    stack: list[list[str]] = []
    root_done = False
    token: str | None = None
    token_expected = b""
    token_index = 0
    token_bytes = bytearray()
    string_escape = False
    unicode_digits = 0
    decoder = codecs.getincrementaldecoder("utf-8")()

    def complete_value() -> None:
        nonlocal root_done
        if stack:
            kind, state = stack[-1]
            if state not in {"value", "value_required"}:
                raise ValueError("JSON value appeared in an invalid container state")
            stack[-1][1] = "comma_or_end"
        elif root_done:
            raise ValueError("JSON contains more than one root value")
        else:
            root_done = True

    def close_container(kind: str) -> None:
        if not stack or stack[-1][0] != kind:
            raise ValueError("JSON closing delimiter does not match its container")
        state = stack[-1][1]
        if state not in {"key_or_end", "value_or_end", "comma_or_end"}:
            raise ValueError("JSON container ended before its value or key")
        stack.pop()
        complete_value()

    def start_value(byte: int) -> None:
        nonlocal token, token_expected, token_index, token_bytes, string_escape
        if byte == 123:
            if len(stack) >= 64:
                raise ValueError("JSON nesting exceeds the 64-level bound")
            stack.append(["object", "key_or_end"])
        elif byte == 91:
            if len(stack) >= 64:
                raise ValueError("JSON nesting exceeds the 64-level bound")
            stack.append(["array", "value_or_end"])
        elif byte == 34:
            token = "string"
            string_escape = False
        elif byte in (116, 102, 110):
            token = "literal"
            token_expected = {116: b"true", 102: b"false", 110: b"null"}[byte]
            token_index = 1
        elif byte == 45 or 48 <= byte <= 57:
            token = "number"
            token_bytes = bytearray((byte,))
        else:
            raise ValueError("JSON value has an invalid leading byte")

    try:
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                decoder.decode(block, final=False)
                index = 0
                while index < len(block):
                    byte = block[index]
                    reprocess = False
                    if token == "string" or token == "key_string":
                        if unicode_digits:
                            if byte not in b"0123456789abcdefABCDEF":
                                raise ValueError("JSON string contains an invalid unicode escape")
                            unicode_digits -= 1
                        elif string_escape:
                            if byte == 117:
                                unicode_digits = 4
                            elif byte not in b'"\\/bfnrt':
                                raise ValueError("JSON string contains an invalid escape")
                            string_escape = False
                        elif byte == 92:
                            string_escape = True
                        elif byte == 34:
                            if token == "key_string":
                                if not stack or stack[-1][0] != "object" or stack[-1][1] != "key":
                                    raise ValueError("JSON object key ended in an invalid state")
                                stack[-1][1] = "colon"
                            else:
                                complete_value()
                            token = None
                        elif byte < 0x20:
                            raise ValueError("JSON string contains an unescaped control byte")
                    elif token == "literal":
                        if token_index < len(token_expected):
                            if byte != token_expected[token_index]:
                                raise ValueError("JSON literal is malformed")
                            token_index += 1
                        else:
                            if byte in (9, 10, 13, 32, 44, 93, 125):
                                token = None
                                complete_value()
                                reprocess = True
                            else:
                                raise ValueError("JSON literal is not delimited")
                    elif token == "number":
                        if byte in (9, 10, 13, 32, 44, 93, 125):
                            if not number_re.fullmatch(bytes(token_bytes)):
                                raise ValueError("JSON number is malformed")
                            token = None
                            complete_value()
                            reprocess = True
                        elif len(token_bytes) >= 128 or byte < 0x20:
                            raise ValueError("JSON number is malformed or exceeds its bound")
                        else:
                            token_bytes.append(byte)
                    else:
                        if byte in (9, 10, 13, 32):
                            pass
                        elif root_done:
                            raise ValueError("JSON contains trailing data")
                        elif stack and stack[-1][0] == "object" and stack[-1][1] in {"key_or_end", "key_required"}:
                            if stack[-1][1] == "key_or_end" and byte == 125:
                                close_container("object")
                            elif byte == 34:
                                token = "key_string"
                                string_escape = False
                                stack[-1][1] = "key"
                            else:
                                raise ValueError("JSON object requires a quoted key")
                        elif stack and stack[-1][1] == "colon":
                            if byte != 58:
                                raise ValueError("JSON object key is not followed by a colon")
                            stack[-1][1] = "value"
                        elif stack and stack[-1][1] == "comma_or_end":
                            if byte == 44:
                                stack[-1][1] = "key_required" if stack[-1][0] == "object" else "value_required"
                            elif byte == (125 if stack[-1][0] == "object" else 93):
                                close_container(stack[-1][0])
                            else:
                                raise ValueError("JSON container requires a comma or closing delimiter")
                        elif stack and stack[-1][1] == "value_or_end" and byte == 93:
                            close_container("array")
                        elif stack and stack[-1][1] == "value_required":
                            stack[-1][1] = "value"
                            start_value(byte)
                        elif stack and stack[-1][1] == "key_required":
                            raise ValueError("JSON object requires a quoted key after a comma")
                        else:
                            if stack and stack[-1][0] == "array" and stack[-1][1] == "value_or_end":
                                stack[-1][1] = "value"
                            start_value(byte)
                    if not reprocess:
                        index += 1
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"cannot read JSON artifact: {error}") from error
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as error:
        raise ValueError(f"JSON artifact is not valid UTF-8: {error}") from error
    if token == "literal" and token_index == len(token_expected):
        token = None
        complete_value()
    elif token == "number" and number_re.fullmatch(bytes(token_bytes)):
        token = None
        complete_value()
    elif token is not None or string_escape or unicode_digits:
        raise ValueError("invalid/truncated JSON token")
    if stack or not root_done:
        raise ValueError("invalid/truncated JSON structure")


def validate_json_stream(path: Path, metadata: dict, expected_page_ids: list[int]) -> None:
    """Validate bounded JSON grammar and the generated ADE metadata contract."""
    _validate_json_syntax(path)
    validated = validate_ade_stream(
        path, str(metadata["schema_version"]), expected_page_ids, MERGE_ELEMENTS
    )
    if (validated.get("total_pages") != metadata.get("total_pages")
            or ("total_chunks" in metadata
                and validated.get("total_chunks") != metadata.get("total_chunks"))):
        raise ValueError("final JSON metadata values do not match the merge result")
    with path.open("rb") as source:
        tail = b""
        for block in iter(lambda: source.read(1024 * 1024), b""):
            window = tail + block
            if b"VISION_SOURCE" in window:
                raise ValueError("public JSON leaked VISION_SOURCE")
            tail = window[-16:]


def validate_output_artifact(path: Path, *, schema_version: str, page_count: int) -> None:
    """Validate an existing bounded ADE artifact before it is reused."""
    if schema_version not in {"ade_landing_ai_v1", "ade_landing_ai_v2"}:
        raise ValueError("unsupported ADE schema version")
    if type(page_count) is not int or not 0 < page_count <= MAX_METADATA_PAGES:
        raise ValueError("ADE page count exceeds its bounded contract")
    validate_json_stream(path, {"schema_version": schema_version, "total_pages": page_count},
                         list(range(page_count)))


def merge_to_temp(
    md_dir: Path,
    temporary_path: Path,
    manifest: dict,
    docling_cache: str | None,
    scaffold_dir: Path | None = None,
) -> dict:
    """Single-pass streaming merge into bounded fragment files, then stream-assemble output (H1)."""
    files = _page_files(md_dir, manifest)
    render_index = _build_render_index(manifest)
    docling_index = _load_docling_index(docling_cache)
    encoder = json.JSONEncoder(ensure_ascii=False)

    total_chunks = 0
    total_grounding = 0
    seen_ids: set[str] = set()

    with tempfile.TemporaryDirectory(prefix=".ade-merge-", dir=temporary_path.parent) as frag_dir_str:
        frag_dir = Path(frag_dir_str)
        os.chmod(frag_dir, 0o700)
        full_frag = frag_dir / "full_md.frag"
        split_frag = frag_dir / "split.frag"
        chunks_frag = frag_dir / "chunks.frag"
        ground_frag = frag_dir / "grounding.frag"

        with (
            full_frag.open("w", encoding="utf-8") as f_full,
            split_frag.open("w", encoding="utf-8") as f_split,
            chunks_frag.open("w", encoding="utf-8") as f_chunks,
            ground_frag.open("w", encoding="utf-8") as f_ground,
        ):
            first_split = True
            first_chunk = True
            first_ground = True
            for idx, path in enumerate(files):
                page_id, markdown = _read_page(path, manifest, render_index)
                scaffold = _load_page_scaffold(page_id, manifest, scaffold_dir, render_index)
                page_png = (render_index.get(page_id) or {}).get("png_path")
                page_grounding: dict = {}
                chunks, clean_markdown = process_page(
                    page_id, markdown, page_grounding, scaffold=scaffold, png_path=page_png
                )

                ids = set(page_grounding)
                if seen_ids.intersection(ids):
                    raise ValueError("duplicate canonical grounding/chunk ID")
                seen_ids.update(ids)
                total_chunks += len(chunks)
                total_grounding += len(page_grounding)
                if total_chunks > MERGE_ELEMENTS or total_grounding > MERGE_ELEMENTS:
                    raise ValueError(f"merge element count exceeds the {MERGE_ELEMENTS}-element bound")

                # 1. top_level.full_markdown escaped string body
                if idx:
                    f_full.write(encoder.encode("\n\n")[1:-1])
                if clean_markdown:
                    f_full.write(encoder.encode(clean_markdown)[1:-1])

                # 2. split_level entry
                if not first_split:
                    f_split.write(",")
                json.dump(
                    {"page_number": page_id, "markdown": clean_markdown},
                    f_split,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                first_split = False

                # 3. chunk_level entries
                for chunk in chunks:
                    if not first_chunk:
                        f_chunks.write(",")
                    json.dump(chunk, f_chunks, ensure_ascii=False, separators=(",", ":"))
                    first_chunk = False

                # 4. grounding / grounding_map entries (serialized once, streamed twice)
                for anchor_id, entry in _build_grounding_map(page_grounding, docling_index).items():
                    if not first_ground:
                        f_ground.write(",")
                    json.dump(anchor_id, f_ground, ensure_ascii=False)
                    f_ground.write(":")
                    json.dump(entry, f_ground, ensure_ascii=False, separators=(",", ":"))
                    first_ground = False

        metadata = {
            "source": manifest.get("source_basename", "document.pdf"),
            "total_pages": len(files),
            "total_chunks": total_chunks,
            "grounded_elements": total_grounding,
            "schema_version": "ade_landing_ai_v2" if docling_cache else "ade_landing_ai_v1",
        }

        with temporary_path.open("wb") as destination:
            os.chmod(temporary_path, 0o600)
            destination.write(b'{"metadata":')
            destination.write(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            destination.write(b',"top_level":{"full_markdown":"')
            _copy_file_stream(full_frag, destination)
            destination.write(b'"},"split_level":[')
            _copy_file_stream(split_frag, destination)
            destination.write(b'],"chunk_level":[')
            _copy_file_stream(chunks_frag, destination)
            destination.write(b'],"grounding":{')
            _copy_file_stream(ground_frag, destination)
            destination.write(b'},"grounding_map":{')
            _copy_file_stream(ground_frag, destination)
            destination.write(b"}}")
            destination.flush()
            os.fsync(destination.fileno())

    return metadata


def main():
    parser = argparse.ArgumentParser(description="Atomically package ADE JSON")
    parser.add_argument("--name", default="final_parsed_document")
    parser.add_argument("--md-dir", default=None)
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--docling-cache", default=None)
    parser.add_argument("--scaffold-dir", default=None)
    parser.add_argument("--export-v2", action="store_true",
                        help="Also write LandingAI ADE Gen2 (dpt-3) hierarchical structure JSON")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.name):
        parser.error("--name may contain only letters, digits, dot, underscore, and hyphen")
    md_dir = Path(args.md_dir or Path.cwd() / ".agents" / "temp" / "temp_md")
    manifest = _load_manifest(args.manifest)
    scaffold_dir = Path(args.scaffold_dir).resolve() if args.scaffold_dir else None
    output_dir = Path(args.output_dir or os.environ.get("PDF_OUTPUT_DIR", Path.cwd() / "pdf-convert-output")).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    final_path = output_dir / f"{args.name}.json"
    provenance_path = output_dir / f"{args.name}.provenance.json"
    v2_path = output_dir / f"{args.name}.ade_v2.json"

    # Clean up any legacy fixed .part file (backward-compatible with stale crash cleanup)
    legacy_part = output_dir / f".{args.name}.json.part"
    if legacy_part.is_symlink() or (legacy_part.exists() and not legacy_part.is_file()):
        raise ValueError("merge temporary path is unsafe")
    legacy_part.unlink(missing_ok=True)

    # M3 fix: unique mkstemp temp path prevents races between concurrent merges.
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{args.name}.json.", suffix=".part", dir=output_dir)
    os.fchmod(tmp_fd, 0o600)
    os.close(tmp_fd)
    temporary_path = Path(tmp_name)
    v2_temp: Path | None = None
    prov_temp: Path | None = None

    try:
        files = _page_files(md_dir, manifest)
        metadata = merge_to_temp(md_dir, temporary_path, manifest, args.docling_cache, scaffold_dir=scaffold_dir)
        validate_json_stream(temporary_path, metadata, [page_num(path.name) for path in files])

        # H4 fix: stage BOTH --export-v2 and provenance.json BEFORE committing final_path!
        export_v2 = args.export_v2 or os.environ.get("PDF_EXPORT_V2") == "1"
        if export_v2:
            v1_payload = _load_bounded_json(temporary_path, 256 * 1024 * 1024, "merged ADE v1 artifact")
            v2_payload = build_landingai_v2_export(v1_payload)
            v2_temp = _stage_json_temp(output_dir, f".{args.name}.ade_v2.json.", v2_payload)

        prov_temp = _stage_json_temp(output_dir, f".{args.name}.provenance.json.", {
            "version": 1,
            "pipeline_version": manifest.get("pipeline_version"),
            "source_sha256": manifest.get("source_sha256"),
            "model_set": manifest.get("model_set"),
            "render_dpi": manifest.get("render_dpi"),
            "slice_size": manifest.get("slice_size"),
            "soft_qa_policy": manifest.get("soft_qa_policy"),
            "policy_fingerprint": manifest.get("policy_fingerprint"),
            "output_sha256": _sha256(temporary_path),
            "schema_version": metadata["schema_version"],
            "page_count": metadata["total_pages"],
        })

        # Commit all staged outputs atomically, then fsync the directory once.
        if v2_temp is not None:
            os.replace(v2_temp, v2_path)
            v2_temp = None
        os.replace(temporary_path, final_path)
        os.replace(prov_temp, provenance_path)
        prov_temp = None

        try:
            directory_fd = os.open(output_dir, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
        print(final_path)
    except Exception as error:
        temporary_path.unlink(missing_ok=True)
        if v2_temp is not None:
            v2_temp.unlink(missing_ok=True)
        if prov_temp is not None:
            prov_temp.unlink(missing_ok=True)
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Lossless PDF auto-splitter and streaming ADE multi-part stitcher.

Allows arbitrarily large PDFs (e.g. 860p, 1,500p, or >200 MB scans) to run
through the frozen per-file cgroup bounds (`<= 256` slices/file, `<= 1,024`
pages/part) without manual splitting, then stitches verified part JSONs into
one unified ADE v1 JSON (+ optional ADE Gen2 `.ade_v2.json` and `.provenance.json`)
with continuous zero-based page indices and rewritten page-scoped IDs.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .ade_grounding import build_landingai_v2_export
from .batch_policy import RECOVERY_RESERVE_BYTES

# Matches `<a id='0-1'>`, `<table id='0-2'>`, `<td id='0-t1-r0-c0'>`, `<th id='0-3'>`.
# Rewrites ONLY the leading page number inside tag id attributes, leaving prose untouched.
_HTML_TAG_ID_RE = re.compile(
    r"""(<(?:a|table|t[dh])(?=[\s/>])[^>]*\s+id\s*=\s*['"])(\d+)(-[^'"]+['"])""",
    re.IGNORECASE,
)
_ID_PREFIX_RE = re.compile(r"^(\d+)(-.+)$")

DEFAULT_MAX_PAGES_PER_PART = 200
COVERAGE_FLOOR = 0.95


class StitchError(RuntimeError):
    """Raised when splitting or stitching cannot prove exact page coverage."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_pdf_page_count(pdf_path: Path) -> int:
    """Return exact PDF page count without the 1,024-page single-job metadata cap."""
    try:
        import fitz

        doc = fitz.open(pdf_path)
        try:
            count = int(doc.page_count)
        finally:
            doc.close()
        if count > 0:
            return count
    except Exception:
        pass
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path), strict=False)
        return len(reader.pages)
    except Exception as exc:
        raise StitchError(f"cannot inspect PDF page count for {pdf_path}: {exc}") from exc


def _write_part_with_fitz(source: Path, dest: Path, start_1based: int, end_1based: int) -> None:
    import fitz

    src = fitz.open(source)
    out = fitz.open()
    try:
        out.insert_pdf(src, from_page=start_1based - 1, to_page=end_1based - 1)
        out.save(str(dest), deflate=True, garbage=3)
    finally:
        out.close()
        src.close()


def _write_part_with_pypdf(source: Path, dest: Path, start_1based: int, end_1based: int) -> None:
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(source), strict=False)
    writer = PdfWriter()
    for idx in range(start_1based - 1, min(end_1based, len(reader.pages))):
        writer.add_page(reader.pages[idx])
    with dest.open("wb") as handle:
        writer.write(handle)


def split_pdf_lossless(
    source_pdf: Path,
    split_dir: Path,
    *,
    max_pages_per_part: int = DEFAULT_MAX_PAGES_PER_PART,
    disk_reserve_bytes: int = RECOVERY_RESERVE_BYTES,
) -> list[dict[str, Any]]:
    """Split a large PDF into deterministic, page-count-verified parts on durable disk.

    If `total_pages <= max_pages_per_part`, returns a single entry referencing
    `source_pdf` directly without copying. Existing valid parts in `split_dir`
    are reused verbatim so resuming mid-book preserves each part's exact job_id.
    """
    if max_pages_per_part < 1:
        raise StitchError("max_pages_per_part must be positive")
    source = source_pdf.resolve(strict=True)
    total_pages = inspect_pdf_page_count(source)
    if total_pages <= 0:
        raise StitchError(f"PDF has zero readable pages: {source}")

    if total_pages <= max_pages_per_part:
        return [{
            "part_index": 1,
            "total_parts": 1,
            "start_page": 1,
            "end_page": total_pages,
            "page_count": total_pages,
            "page_offset": 0,
            "path": str(source),
            "is_split_part": False,
        }]

    split_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    source_size = source.stat().st_size
    free_bytes = shutil.disk_usage(split_dir).free
    if free_bytes < disk_reserve_bytes + source_size * 2:
        raise StitchError(
            f"insufficient disk headroom to split {source.name}: "
            f"free={free_bytes}, required={disk_reserve_bytes + source_size * 2}"
        )

    n_parts = math.ceil(total_pages / max_pages_per_part)
    span = math.ceil(total_pages / n_parts)
    parts: list[dict[str, Any]] = []
    for idx in range(n_parts):
        start_p = idx * span + 1
        end_p = min(total_pages, (idx + 1) * span)
        if start_p > total_pages:
            break
        expected = end_p - start_p + 1
        part_path = split_dir / f"part-{idx + 1:04d}_p{start_p:05d}-{end_p:05d}.pdf"

        # Reuse an intact existing part verbatim to keep inode/sha256/job_id stable on resume!
        reuse = False
        if part_path.is_file() and not part_path.is_symlink() and part_path.stat().st_size > 0:
            try:
                if inspect_pdf_page_count(part_path) == expected:
                    reuse = True
            except StitchError:
                reuse = False

        if not reuse:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{part_path.name}.", suffix=".part", dir=split_dir)
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                try:
                    _write_part_with_fitz(source, tmp_path, start_p, end_p)
                    got = inspect_pdf_page_count(tmp_path)
                except Exception:
                    got = -1
                if got != expected:
                    tmp_path.unlink(missing_ok=True)
                    _write_part_with_pypdf(source, tmp_path, start_p, end_p)
                    got = inspect_pdf_page_count(tmp_path)
                if got != expected:
                    raise StitchError(
                        f"lossless split verification failed for part {idx + 1}: expected {expected} pages, got {got}"
                    )
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, part_path)
            finally:
                tmp_path.unlink(missing_ok=True)

        parts.append({
            "part_index": idx + 1,
            "total_parts": n_parts,
            "start_page": start_p,
            "end_page": end_p,
            "page_count": expected,
            "page_offset": start_p - 1,
            "path": str(part_path.resolve()),
            "is_split_part": True,
        })
    return parts


def _rewrite_id(raw_id: str, page_offset: int) -> str:
    if page_offset == 0:
        return raw_id
    match = _ID_PREFIX_RE.match(raw_id)
    if not match:
        return raw_id
    return f"{int(match.group(1)) + page_offset}{match.group(2)}"


def _rewrite_markdown_ids(text: str, page_offset: int) -> str:
    if page_offset == 0 or not text:
        return text
    return _HTML_TAG_ID_RE.sub(
        lambda m: f"{m.group(1)}{int(m.group(2)) + page_offset}{m.group(3)}",
        text,
    )


def _copy_file_stream(src_path: Path, destination) -> None:
    with src_path.open("rb") as src:
        while True:
            buf = src.read(1024 * 1024)
            if not buf:
                break
            destination.write(buf)


def _stage_json_temp(directory: Path, prefix: str, payload: dict[str, Any]) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".part", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        return Path(tmp_name)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _stage_text_temp(directory: Path, prefix: str, text: str) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".part", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        return Path(tmp_name)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def stitch_part_artifacts(
    part_entries: list[dict[str, Any]],
    output_json: Path,
    *,
    source_basename: str,
    source_sha256: str,
    total_source_pages: int,
    primary_format: str = "v2",
    export_v1: bool = False,
    export_v2: bool = False,
    provenance_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stream-stitch ordered part ADE JSON artifacts into one unified book JSON.

    Each element of `part_entries` must provide:
      - `output_json`: path to the part's validated internal ADE v1 JSON
      - `page_offset`: zero-based page offset of this part inside the full book

    Rewrites page numbers and all `{pnum}-*` anchor/table/cell IDs consistently,
    verifies page coverage >= 95% of `total_source_pages`, validates JSON syntax
    and zero `VISION_SOURCE` leakage, and commits `<book>.json` (defaulting to
    LandingAI Gen2 `dpt-3` OpenAPI v1.1.0 when `primary_format="v2"`),
    `.provenance.json`, and optional `.ade_v1.json` / `.ade_v2.json` atomically.
    """
    if not part_entries:
        raise StitchError("cannot stitch an empty part list")
    if primary_format not in {"v2", "v1"}:
        raise StitchError(f"unsupported primary_format: {primary_format}")
    output_json = output_json.resolve()
    output_dir = output_json.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = output_json.stem
    provenance_path = output_dir / f"{stem}.provenance.json"
    md_path = output_dir / f"{stem}.md"
    v2_path = output_dir / f"{stem}.ade_v2.json"
    v1_path = output_dir / f"{stem}.ade_v1.json"

    encoder = json.JSONEncoder(ensure_ascii=False)
    total_pages = 0
    total_chunks = 0
    total_grounding = 0
    schema_version = "ade_landing_ai_v1"
    seen_ids: set[str] = set()

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{output_json.name}.", suffix=".part", dir=output_dir)
    os.fchmod(tmp_fd, 0o600)
    os.close(tmp_fd)
    temporary_path = Path(tmp_name)
    v2_temp: Path | None = None
    md_temp: Path | None = None
    prov_temp: Path | None = None

    try:
        if primary_format != "v2":
            md_fd, md_tmp_name = tempfile.mkstemp(prefix=f".{stem}.md.", suffix=".part", dir=output_dir)
            os.fchmod(md_fd, 0o600)
            os.close(md_fd)
            md_temp = Path(md_tmp_name)

        with tempfile.TemporaryDirectory(prefix=".ade-stitch-", dir=output_dir) as frag_dir_str:
            frag_dir = Path(frag_dir_str)
            os.chmod(frag_dir, 0o700)
            full_frag = frag_dir / "full_md.frag"
            split_frag = frag_dir / "split.frag"
            chunks_frag = frag_dir / "chunks.frag"
            ground_frag = frag_dir / "grounding.frag"

            raw_md_handle = md_temp.open("w", encoding="utf-8") if md_temp is not None else None
            try:
                with (
                    full_frag.open("w", encoding="utf-8") as f_full,
                    split_frag.open("w", encoding="utf-8") as f_split,
                    chunks_frag.open("w", encoding="utf-8") as f_chunks,
                    ground_frag.open("w", encoding="utf-8") as f_ground,
                ):
                    first_page = True
                    first_chunk = True
                    first_ground = True

                    for part in part_entries:
                        part_path = Path(part["output_json"])
                        page_offset = int(part.get("page_offset", total_pages))
                        if not part_path.is_file() or part_path.is_symlink():
                            raise StitchError(f"missing or unsafe part artifact: {part_path}")
                        payload = json.loads(part_path.read_text(encoding="utf-8"))
                        if not isinstance(payload, dict):
                            raise StitchError(f"part artifact is not a JSON object: {part_path}")
                        meta = payload.get("metadata") or {}
                        if meta.get("schema_version") == "ade_landing_ai_v2":
                            schema_version = "ade_landing_ai_v2"

                        # 1. Split level & full_markdown (rebuilt directly from rewritten pages)
                        splits = payload.get("split_level") or []
                        for sp in splits:
                            new_p = int(sp["page_number"]) + page_offset
                            rewritten_md = _rewrite_markdown_ids(str(sp.get("markdown", "")), page_offset)
                            if "VISION_SOURCE" in rewritten_md:
                                raise StitchError(f"part artifact leaked VISION_SOURCE: {part_path}")
                            if not first_page:
                                f_full.write(encoder.encode("\n\n")[1:-1])
                                if raw_md_handle is not None:
                                    raw_md_handle.write("\n\n")
                                f_split.write(",")
                            if rewritten_md:
                                f_full.write(encoder.encode(rewritten_md)[1:-1])
                                if raw_md_handle is not None:
                                    raw_md_handle.write(rewritten_md)
                            json.dump(
                                {"page_number": new_p, "markdown": rewritten_md},
                                f_split,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            first_page = False
                            total_pages += 1

                        # 2. Chunk level
                        for ch in payload.get("chunk_level") or []:
                            new_cid = _rewrite_id(str(ch["chunk_id"]), page_offset)
                            new_p = int(ch["page_number"]) + page_offset
                            rewritten_content = _rewrite_markdown_ids(str(ch.get("content", "")), page_offset)
                            if not first_chunk:
                                f_chunks.write(",")
                            json.dump(
                                {
                                    "chunk_id": new_cid,
                                    "page_number": new_p,
                                    "type": ch.get("type", "chunkText"),
                                    "content": rewritten_content,
                                },
                                f_chunks,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            first_chunk = False
                            total_chunks += 1

                        # 3. Grounding / grounding_map
                        g_source = payload.get("grounding") or payload.get("grounding_map") or {}
                        for raw_gid, entry in g_source.items():
                            new_gid = _rewrite_id(str(raw_gid), page_offset)
                            if new_gid in seen_ids:
                                raise StitchError(f"duplicate stitched grounding ID: {new_gid}")
                            seen_ids.add(new_gid)
                            new_entry = dict(entry)
                            if isinstance(new_entry.get("page"), int):
                                new_entry["page"] = int(new_entry["page"]) + page_offset
                            if isinstance(new_entry.get("position"), dict):
                                pos = dict(new_entry["position"])
                                if pos.get("chunk_id"):
                                    pos["chunk_id"] = _rewrite_id(str(pos["chunk_id"]), page_offset)
                                new_entry["position"] = pos
                            if not first_ground:
                                f_ground.write(",")
                            json.dump(new_gid, f_ground, ensure_ascii=False)
                            f_ground.write(":")
                            json.dump(new_entry, f_ground, ensure_ascii=False, separators=(",", ":"))
                            first_ground = False
                            total_grounding += 1
            finally:
                if raw_md_handle is not None:
                    raw_md_handle.flush()
                    os.fsync(raw_md_handle.fileno())
                    raw_md_handle.close()

            if total_source_pages > 0 and total_pages != total_source_pages:
                raise StitchError(
                    f"stitched coverage too low: {total_pages}/{total_source_pages} pages "
                    f"(exact {total_source_pages} pages required)"
                )

            metadata = {
                "source": source_basename,
                "total_pages": total_pages,
                "total_chunks": total_chunks,
                "grounded_elements": total_grounding,
                "schema_version": schema_version,
            }
            with temporary_path.open("wb") as dst:
                os.chmod(temporary_path, 0o600)
                dst.write(b'{"metadata":')
                dst.write(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                dst.write(b',"top_level":{"full_markdown":"')
                _copy_file_stream(full_frag, dst)
                dst.write(b'"},"split_level":[')
                _copy_file_stream(split_frag, dst)
                dst.write(b'],"chunk_level":[')
                _copy_file_stream(chunks_frag, dst)
                dst.write(b'],"grounding":{')
                _copy_file_stream(ground_frag, dst)
                dst.write(b'},"grounding_map":{')
                _copy_file_stream(ground_frag, dst)
                dst.write(b"}}")
                dst.flush()
                os.fsync(dst.fileno())

        # Incremental syntax & VISION_SOURCE verification (O(1) RAM)
        from step3_merge import _validate_json_syntax

        _validate_json_syntax(temporary_path)
        with temporary_path.open("rb") as src:
            tail = b""
            for block in iter(lambda: src.read(1024 * 1024), b""):
                win = tail + block
                if b"VISION_SOURCE" in win:
                    raise StitchError("stitched public JSON leaked VISION_SOURCE")
                tail = win[-16:]

        # Stage final primary output (LandingAI Gen2 by default) + optional legacy sidecar
        v2_written: str | None = None
        v1_written: str | None = None
        final_schema_version = schema_version
        if primary_format == "v2":
            if temporary_path.stat().st_size > 256 * 1024 * 1024:
                raise StitchError("stitched artifact exceeds 256 MiB bound for Gen2 structure export")
            v1_loaded = json.loads(temporary_path.read_text(encoding="utf-8"))
            v2_payload = build_landingai_v2_export(v1_loaded)
            v2_temp = _stage_json_temp(output_dir, f".{stem}.gen2.json.", v2_payload)
            _validate_json_syntax(v2_temp)
            md_temp = _stage_text_temp(output_dir, f".{stem}.md.", str(v2_payload.get("markdown") or ""))
            final_schema_version = str(v2_payload["metadata"]["schema_version"])
            primary_sha = sha256_file(v2_temp)
            v2_written = str(output_json)
            if export_v1:
                v1_written = str(v1_path)
        else:
            primary_sha = sha256_file(temporary_path)
            if export_v2 and temporary_path.stat().st_size <= 256 * 1024 * 1024:
                v1_loaded = json.loads(temporary_path.read_text(encoding="utf-8"))
                v2_payload = build_landingai_v2_export(v1_loaded)
                v2_temp = _stage_json_temp(output_dir, f".{stem}.ade_v2.json.", v2_payload)
                v2_written = str(v2_path)

        prov_payload = {
            "version": 1,
            "stitched_parts": len(part_entries),
            "source_basename": source_basename,
            "source_sha256": source_sha256,
            "source_pages": total_source_pages,
            "page_count": total_pages,
            "schema_version": final_schema_version,
            "output_sha256": primary_sha,
            **(provenance_meta or {}),
        }
        prov_temp = _stage_json_temp(output_dir, f".{stem}.provenance.json.", prov_payload)

        if primary_format == "v2":
            assert v2_temp is not None
            if export_v1:
                os.replace(temporary_path, v1_path)
            else:
                temporary_path.unlink(missing_ok=True)
            os.replace(v2_temp, output_json)
            v2_temp = None
        else:
            if v2_temp is not None:
                os.replace(v2_temp, v2_path)
                v2_temp = None
            os.replace(temporary_path, output_json)
        if md_temp is not None:
            os.replace(md_temp, md_path)
            md_temp = None
        os.replace(prov_temp, provenance_path)
        prov_temp = None

        try:
            dir_fd = os.open(output_dir, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

        return {
            "output_json": str(output_json),
            "output_md": str(md_path),
            "provenance_json": str(provenance_path),
            "ade_v2_json": v2_written,
            "ade_v1_json": v1_written,
            "metadata": {**metadata, "page_count": total_pages, "schema_version": final_schema_version},
        }
    except Exception:
        temporary_path.unlink(missing_ok=True)
        if v2_temp is not None:
            v2_temp.unlink(missing_ok=True)
        if md_temp is not None:
            md_temp.unlink(missing_ok=True)
        if prov_temp is not None:
            prov_temp.unlink(missing_ok=True)
        raise

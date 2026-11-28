#!/usr/bin/env python3
"""Headless page-vision extractor routed strictly through local vertex-gate.

Never calls aiplatform.googleapis.com directly, never reads Google login files,
and never retries 423 (GATE_STOPPED), 429 (GATE_DAILY_CAP), or 400/403 policy errors.
Intended for unattended batch conversion (Route B and run-folder.sh cgroup workers)
when interactive agy subagents are not used. Respects vertex-gate's pacing and quotas.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.cv_grounding import format_scaffold_for_prompt

DEFAULT_GATE_URL = "http://127.0.0.1:8795"
DEFAULT_PROJECT = "project-b32d133a-6dcb-493e-b0a"
DEFAULT_MODEL = "gemini-2.5-pro"
ALLOWED_GATE_HOSTS = {"127.0.0.1", "localhost"}
# Vertex inlineData payload cap is 20 MiB after base64 (~14.5 MiB raw). Keep a safe margin.
MAX_INLINE_IMAGE_BYTES = 14 * 1024 * 1024
_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")


class GateStopError(RuntimeError):
    """Stop immediately — vertex-gate reported 423 stopped, 429 daily cap, or policy block."""


def _validate_gate_url(gate_url: str) -> str:
    parsed = urllib.parse.urlparse(gate_url)
    if parsed.scheme != "http" or parsed.hostname not in ALLOWED_GATE_HOSTS:
        raise GateStopError(
            f"refusing non-local Vertex URL ({gate_url}); Gemini on Vertex must go through http://127.0.0.1:8795"
        )
    return gate_url.rstrip("/")


def _extract_rest_contract(template_text: str) -> str:
    """Strip slice-filesystem placeholders from ade_prompt_vision.txt for stateless REST calls."""
    marker = "LandingAI ADE extraction contract:"
    idx = template_text.find(marker)
    body = template_text[idx:] if idx >= 0 else template_text
    # Remove any accidental template placeholder tokens before sending to REST API.
    return _PLACEHOLDER_RE.sub("", body).strip()


def _prepare_inline_image(png_path: Path) -> tuple[str, str]:
    """Return (mime_type, base64_data) guaranteed under Vertex's 20 MiB inline limit."""
    raw = png_path.read_bytes()
    if len(raw) <= MAX_INLINE_IMAGE_BYTES:
        return "image/png", base64.b64encode(raw).decode("ascii")

    # Compress oversized dense scan PNG to high-quality JPEG in memory solely for the REST request.
    # The canonical PNG file and its sha256 on disk remain untouched for VISION_SOURCE binding.
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as img:
        rgb = img.convert("RGB")
        for quality in (92, 85, 78):
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= MAX_INLINE_IMAGE_BYTES:
                return "image/jpeg", base64.b64encode(data).decode("ascii")
        # Final bounded resize if still above cap
        scale = (MAX_INLINE_IMAGE_BYTES / max(1, len(data))) ** 0.5 * 0.9
        resized = rgb.resize((max(64, int(rgb.width * scale)), max(64, int(rgb.height * scale))))
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=82, optimize=True)
        data = buf.getvalue()
        if len(data) > MAX_INLINE_IMAGE_BYTES:
            raise RuntimeError(f"page image exceeds {MAX_INLINE_IMAGE_BYTES}-byte Vertex inline limit even after compression")
        return "image/jpeg", base64.b64encode(data).decode("ascii")


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def call_vertex_gate_page(
    png_path: Path,
    png_sha256: str,
    page_id: int,
    prompt_text: str,
    scaffold_text: str,
    *,
    gate_url: str = DEFAULT_GATE_URL,
    project: str = DEFAULT_PROJECT,
    model: str = DEFAULT_MODEL,
    timeout_s: int = 180,
) -> str:
    """Send one rendered page PNG + ADE contract + CV scaffold through vertex-gate."""
    base = _validate_gate_url(gate_url)
    endpoint = (
        f"{base}/v1beta1/projects/{project}/locations/global/"
        f"publishers/google/models/{model}:generateContent"
    )
    mime_type, img_b64 = _prepare_inline_image(png_path)
    contract_body = _extract_rest_contract(prompt_text)
    user_instruction = (
        f"SINGLE-PAGE REST EXTRACTION FOR page_{page_id}.md (zero-based page_id={page_id}, "
        f"1-based source page={page_id + 1}).\n"
        f"Line 1 of your output MUST be exactly:\n"
        f"<!-- VISION_SOURCE: {png_path.resolve()} sha256={png_sha256} -->\n"
        "For a genuinely blank page, output ONLY that marker followed by:\n"
        "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n\n"
        f"{contract_body}\n\n"
        f"{scaffold_text}\n\n"
        f"Return ONLY the raw Markdown content for page_{page_id}.md without wrapping in triple backticks."
    )
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": mime_type, "data": img_b64}},
                {"text": user_instruction},
            ],
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 16384},
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Gate-Tool": "pdf-convert",
            "X-Gate-Purpose": "ade-page-ocr",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:400]
        if err.code in {400, 403, 423, 429}:
            raise GateStopError(f"vertex-gate HTTP {err.code} — stop without retry: {detail}") from err
        raise RuntimeError(f"vertex-gate transient HTTP {err.code}: {detail}") from err
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, json.JSONDecodeError) as err:
        raise RuntimeError(f"vertex-gate network/decode error: {err}") from err

    candidates = body.get("candidates") or []
    if not candidates:
        block_reason = (body.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"vertex-gate returned no candidates (blockReason={block_reason})")
    cand = candidates[0]
    finish_reason = cand.get("finishReason")
    if finish_reason is not None and finish_reason not in {"STOP", "FINISH_REASON_UNSPECIFIED"}:
        raise RuntimeError(f"vertex-gate returned non-STOP finishReason={finish_reason}")

    parts = cand.get("content", {}).get("parts", [])
    # H5 fix: filter out Gemini thinking parts (`thought: True`) so internal reasoning never leaks into Markdown.
    text = "".join(
        str(p.get("text", ""))
        for p in parts
        if isinstance(p, dict) and not p.get("thought")
    ).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    if not text or len(text) < 20:
        raise RuntimeError(f"vertex-gate returned empty or trivially short output for page_{page_id}")
    if "VISION_SOURCE" not in text:
        text = f"<!-- VISION_SOURCE: {png_path.resolve()} sha256={png_sha256} -->\n{text}"
    return text + "\n"


def _select_rendered_pages(manifest: dict, slice_id: str | None) -> list[dict]:
    if slice_id:
        for slc in manifest.get("slices", []) or []:
            if isinstance(slc, dict) and slc.get("slice_id") == slice_id:
                return list(slc.get("rendered_pages", []))
        raise ValueError(f"slice_id '{slice_id}' not found in manifest")
    return list(manifest.get("rendered_pages", []))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract one prepared manifest's pages through vertex-gate")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--md-dir", type=Path, default=None, help="Optional override for output page_*.md directory")
    parser.add_argument("--slice-id", default=None, help="Extract only one declared slice from manifest.slices")
    parser.add_argument("--model", default=os.environ.get("PDF_VERTEX_MODEL", DEFAULT_MODEL))
    parser.add_argument("--gate-url", default=os.environ.get("PDF_VERTEX_GATE_URL", DEFAULT_GATE_URL))
    parser.add_argument("--project", default=os.environ.get("PDF_VERTEX_PROJECT", DEFAULT_PROJECT))
    parser.add_argument("--overwrite", action="store_true", help="Re-extract pages even if page_<id>.md already exists")
    args = parser.parse_args(argv)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    md_dir = args.md_dir or Path(manifest["md_dir"])
    md_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    prompt_text = (SCRIPT_DIR / "ade_prompt_vision.txt").read_text(encoding="utf-8")

    items = _select_rendered_pages(manifest, args.slice_id)
    written: list[str] = []
    for item in items:
        pid = int(item["page_id"])
        out_path = md_dir / f"page_{pid}.md"
        if not args.overwrite and out_path.is_file() and out_path.stat().st_size >= 20:
            existing = out_path.read_text(encoding="utf-8", errors="ignore")
            if str(item["png_sha256"]).lower() in existing.lower():
                continue
        png_path = Path(item["png_path"])
        scaf_text = ""
        scaf_path = item.get("scaffold_path")
        if scaf_path and Path(scaf_path).is_file():
            scaf_text = format_scaffold_for_prompt(json.loads(Path(scaf_path).read_text(encoding="utf-8")))
        try:
            md = call_vertex_gate_page(
                png_path,
                str(item["png_sha256"]),
                pid,
                prompt_text,
                scaf_text,
                gate_url=args.gate_url,
                project=args.project,
                model=args.model,
            )
        except GateStopError as exc:
            print(f"STOP: {exc}", file=sys.stderr)
            return 2
        except RuntimeError as exc:
            print(f"ERROR (page_{pid}): {exc}", file=sys.stderr)
            return 1
        _write_text_atomic(out_path, md)
        written.append(str(out_path))
    print(json.dumps({"written": written}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

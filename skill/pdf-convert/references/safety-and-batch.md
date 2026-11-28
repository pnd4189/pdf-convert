# Safety Limits, Batch Operation, and Recovery

Load this reference when converting large PDFs (> 200 MB or > 250 pages), running
unattended headless batches via `vertex-gate` / `run-folder.sh`, or recovering/pruning
failed checkpoints.

## 1. Frozen safety limits (`scripts/lib/batch_policy.py`)

| Limit | Frozen value | Reason |
|---|---|---|
| Normal / medium / extreme slice | `4 / 2 / 1` pages at `300 / 250 / 200` DPI | Bounds image RAM and model context |
| Large PDF threshold | `> 200,000,000` bytes | Starts at 200 DPI, 1-page slices; CLI `--dpi`/`--slice-size` cannot raise above this cap |
| Decoded pixels | `20,000,000 / page`, `40,000,000 / slice` | Enforced slice-wide across contiguous or sparse `--pages` |
| Encoded PNGs per slice | `32 MiB` (DPI ladder `300 → 250 → 200 → 150`) | Keeps multimodal payload bounded |
| Prompt / model output / page | `64 KiB` prompt, `32 MiB / slice`, `8 MiB / page` | Prevents runaway token output |
| Metadata & merge ceiling | `1,024` pages, `256 MiB` markdown, `1,000,000` elements | Bounds streaming merge and full-document QA |
| Slice directory cap | `64` files (slice-scoped QA); `1,024` (full-job manifest QA) | Bounds untrusted slice writes while supporting 1,024-page books |
| Disk headroom | `>= 5 GiB` free after worst-case write | Prevents partial writes on full disk |
| Retries per slice | `<= 3` fresh attempts | Prevents infinite retry loops on unreadable scans |

Do not raise or bypass these limits. If a scanned book exceeds 250 pages (e.g. an 860-page
volume), split it into `<= 250`-page parts with `pypdf` or Ghostscript before batch conversion.

## 2. Headless `vertex-gate` rules (`scripts/vertex_gate_vision.py`)

Google suspended the shared Vertex project on 2026-11-17 (reinstated 2026-11-22). Every
unattended Gemini call on this machine must comply with the local gate:

- Endpoint: `http://127.0.0.1:8795` ONLY (`X-Gate-Tool: pdf-convert`). Direct calls to
  `aiplatform.googleapis.com` and reading Google credential files are forbidden.
- Pacing: `vertex-gate` enforces >= 3 s between calls across M6 and the Oracle VM and
  caps `single` requests at 600/day (200/day in M6 fallback mode). Never run parallel thread
  pools or retry loops against the gate (`safe_pdf_pipeline.py` runs slices strictly sequentially).
- Payload safety: PNGs exceeding 14 MiB raw (near Vertex's 20 MiB base64 inline limit) are
  automatically JPEG-compressed in memory for the REST request while preserving the canonical
  PNG path and sha256 for `VISION_SOURCE`.
- Hard-stop HTTP codes (exit code `2`, never retried):
  - `423 GATE_STOPPED` (or `403` terms/policy): halt immediately, notify the owner, never retry.
  - `429 GATE_DAILY_CAP`: halt until the next day (Vietnam time).
  - `400 GATE_CHILD_CONTENT` / `GATE_AUDIO_INPUT`: never send child-targeted prompts or audio.

Check live gate status before starting a large unattended batch:

```bash
curl -s http://127.0.0.1:8795/status
```

## 3. Cgroup supervisor (`run-folder.sh`), resume, and checkpoint pruning

`run-folder.sh` runs prepare, render + CV scaffolds, sequential `vertex_gate_vision.py` (no
`agy.real -p` subprocess), QA, and single-pass merge inside transient systemd user units with
`MemoryHigh`, `MemoryMax`, `MemorySwapMax=0`, `TasksMax`, `RuntimeMaxSec`, and
`ProtectHome=tmpfs`. It requires a private `XDG_RUNTIME_DIR` for all subcommands including `prune`.

```bash
# Dry-run plan (no conversion)
bash "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh" --file "/abs/doc.pdf" --dry-run

# Inspect or reclaim retained failed checkpoints under the global lock
bash "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh" prune --dry-run
bash "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh" prune --yes
```

## 4. Troubleshooting

| Symptom | Root cause | Fix |
|---|---|---|
| `work_dir already belongs to a different PDF or page set` | Reused `--work-dir` has stale manifest or `page_*.md` | Use a fresh `--work-dir` or pass `--clean` |
| QA `HARD_FAIL`: box invalid | Inverted `[r < l]` or `[ymin, xmin, ymax, xmax]` swap | Re-run that slice with CV scaffold boxes; ensure `[left, top, right, bottom]` |
| QA `HARD_FAIL`: ungrounded or duplicate `<td>` | Missing, duplicated, or wrong-page-prefix `id='N-K'` | Re-extract slice with worked HTML example; ensure unique `{pnum}-` IDs |
| QA `SOFT_REJECT`: missing figure on table with arrows | `has_diagonal_overlay: true` without `<:: ... : figure ::>` | Append `<:: [DIAGRAM] ... : figure ::>` after `</table>` describing connectors |
| `DPI ladder exhausted` | Ultra-dense scan exceeds 32 MiB PNG/slice even at 150 DPI | Reduce `--slice-size 1` |
| `vertex-gate HTTP 423` or `429` (exit 2) | Gate stopped or daily cap reached | Stop immediately; do not retry or switch endpoints |

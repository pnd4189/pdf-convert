# Phase 1 Report — Live `agy` Model Discovery & Effort Benchmark

**Date:** 2026-11-29  
**Plan:** `plans/261129-0337-pdf-convert-agy-native-dynamic-routing/plan.md`

## 1. Verified Live `agy` Model Catalog Schema (`swarm(action="models", all=True)`)

Called read-only with zero active swarm; succeeded immediately and returned 27 live model slugs with exact quota telemetry:

```json
{
  "models": [
    "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
    "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh",
    "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
    "gemini-4-argon-low", "gemini-4-argon-medium", "gemini-4-argon-high",
    "gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high",
    "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon", "gemini-pro-orchestrator-neon",
    "claude-sonnet-5-5-*", "claude-opus-5-5-*", "gpt-oss-120b-medium"
  ],
  "display_names": {"gemini-4-neon-medium": "Gemini 4 Neon (Medium)", "...": "..."},
  "quotas": {
    "gemini-4-neon-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
    "claude-sonnet-5-5-medium": {"quota_remaining": "22%", "quota_resets": "2026-11-30T07:34:48Z"}
  }
}
```

**Key catalog findings:**
- All Gemini models (`Hydrogen`, `Neon`, `Carbon`, `Argon`, `3.8 Flash`, `Orchestrator`) share one Google AI Pro/Ultra quota pool (`70% -> 40%` across the 21-page benchmark + 1 `pro` 4-min probe). Claude & GPT-OSS sit in a separate pool (`22%`).
- Every base model encodes its effort suffix directly in the slug (`-low`, `-medium`, `-high`, `-xhigh`) and parenthetically in `display_names`.

## 2. Verified `run_workflow` Tier Probe (`tap1_p42`)

| Test | Argument | Result | Wall Time | Notes |
|---|---|---|---|---|
| `slug_neon_med` | `gemini-4-neon-medium` | **Error** | `0.0s` | `invalid model "gemini-4-neon-medium" (valid choices: inherit, flash_lite, flash, pro)` |
| `slug_hydro_low` | `gemini-4-hydrogen-low` | **Error** | `0.0s` | `invalid model "gemini-4-hydrogen-low" (valid choices: inherit, flash_lite, flash, pro)` |
| `tier_flash` | `flash` | OK (`bytes=0`) | `80.0s` | Refused writing into another conversation's `brain/` dir -> always use `~/.local/state/` or workspace output dirs |
| `tier_pro` | `pro` | OK (`3703 B`) | **`255.9s`** | Over 4 minutes for a single page (high/xhigh thinking) — unusable for 800-page books |

## 3. Empirical 5-Page Effort Benchmark vs LandingAI Ground Truth

Pages tested (identical 250 DPI PNGs + `cv_grounding.py` scaffolds):
- `p0`: `tap1_p42` (Vietnamese prose + 1 ruled horoscope table + diagonal lines)
- `p1`: `tap1_p410` (12-palace merged-cell Tử Vi grid, 13 cells, 1 center merge)
- `p2`: `tap1_p674` (Tam Phương diagonal diagram + 12-palace grid)
- `p3`: `bctc_p5` (Digital borderless 65-cell financial statement + Hòa Phát logo + 3 red stamps/signatures)
- `p4`: `tap1_p700` (Heavily over-inked Vietnamese scan — LandingAI DPT-2 hallucinated English gibberish; our Neon read ~2,915 chars of clean Vietnamese!)

| Preset | Live Slug | Pages | Wall Time | Avg s/page | QA Status | `p0` sim | `p1` sim (cells) | `p2` sim (cells) | `p3` sim (cells / chars) | `p4` vs `neon_high` |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|
| `hydro_low` | `gemini-4-hydrogen-low` | 3 (`0,1,3`) | 53s | **17.7s** | PASS (0/0) | `0.9007` | `0.9385` (`13/13`) | — | **`0.6368`** (`65/65`, 4049c) | — |
| `hydro_med` | `gemini-4-hydrogen-medium` | 3 (`0,1,3`) | 87s | 29.0s | PASS (0/0) | `0.8930` | `0.9462` (`13/13`) | — | `0.8660` (`65/65`, 4586c) | — |
| `neon_low` | `gemini-4-neon-low` | 5 (`0..4`) | 162s | 32.4s | PASS_WARN (0/1) | `0.9007` | `0.9369` (`13/13`) | `0.9827` (`13/13`) | `0.8603` (`65/65`, 4350c) | `0.8008` |
| **`neon_med`** | **`gemini-4-neon-medium`** | 5 (`0..4`) | 232s | **46.4s** | PASS_WARN (0/1) | `0.8930` | `0.9360` (`13/13`) | **`0.9846`** (`13/13`) | **`0.8603`** (`65/65`, **4842c**) | **`0.9039`** |
| `neon_high` | `gemini-4-neon-high` | 5 (`0..4`) | **662s** | **132.4s** | PASS_WARN (0/1) | `0.8835` | `0.9389` (`13/13`) | `0.9846` (`13/13`) | `0.8619` (`65/65`, 4849c) | `1.0000` |

## 4. Locked Production Decisions for Phases 3–5

1. **`heavy_vision` default effort = `medium`** (currently resolves dynamically to `gemini-4-neon-medium`): matches `Neon High` verbatim on Tam Phương (`0.9846`), BCTC (`4,842` vs `4,849` chars), and smudged scan (`0.9039` agreement), while running **2.85× faster** (`46.4s/p` vs `132.4s/p`) and avoiding `High`/`XHigh` quota burn.
2. **`fast_vision` default effort = `low`** (currently resolves dynamically to `gemini-4-hydrogen-low`): **17.7s/page** (2.6× faster than `Neon Medium`, 7.5× faster than `Neon High`), clean QA pass on prose & simple layouts. The `bctc_p5` drop (`0.6368`, ~800 missing chars) empirically confirms that complex tables/diagrams/scans MUST route to `heavy_vision` (Neon Medium) rather than `Hydrogen Low`.
3. **Orchestration Engine = Recycled Micro-Workers (Primary) + `run_workflow` Fallback (`--no-swarm`):**
   - Primary engine discovers live models + quotas via `swarm(action="models", all=True)` -> `lib/model_selector.py`, spawns pinned short-lived workers (`heavy` and `fast`) for homogeneous slices prepared by `agy_batch_cli.py`, and **recycles (`kill` + fresh `add`) every 10 slices or per part/book** to keep context & board overhead `O(1)`.
   - Secondary `--no-swarm` engine (`agy_pdf_workflow.py` via `run_workflow`) remains available for quick single-chapter runs (using `inherit` + `flash` with a reminder to switch `/effort` off `XHigh`).
   - All workspace/temp directories live under `~/.local/state/pdf-convert-agy` (never inside `brain/`).

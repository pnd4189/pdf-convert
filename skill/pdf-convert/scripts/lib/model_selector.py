#!/usr/bin/env python3
"""Future-proof dynamic agy model resolver (zero hardcoded model IDs).

Parses the live model catalog returned by `swarm(action="models", all=True)` and
selects capability roles (`heavy_vision`, `fast_vision`, `fallback_vision`) using
family/generation capability ranking, empirically benchmarked effort preferences
(Phase 1: heavy='medium', fast='low'), and live `quota_remaining` telemetry.

Works across current Gemini 4 models (Neon, Hydrogen, Carbon, Argon, 3.8 Flash)
and forward-compatibly across future Gemini generations or model renames.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_HEAVY_EFFORT = "medium"
DEFAULT_FAST_EFFORT = "low"
DEFAULT_MIN_QUOTA_PCT = 5.0

_EFFORT_RE = re.compile(r"-(xhigh|high|medium|low)$", re.IGNORECASE)
_GEMINI_GEN_RE = re.compile(r"gemini-(\d+(?:\.\d+)?)", re.IGNORECASE)
_EXCLUDED_TOKENS = ("orchestrator", "tts", "image", "embed", "nano-banana", "audio", "veo", "gpt-oss")
_MID_FRONTIER_TOKENS = ("neon", "pro", "nova", "plus", "sonnet")
_FAST_TOKENS = ("hydrogen", "flash", "lite", "mini", "fast", "helium", "haiku")
_HEAVY_FRONTIER_TOKENS = ("carbon", "argon", "ultra", "opus")


@dataclass(frozen=True)
class ModelCandidate:
    slug: str
    display_name: str
    provider: str
    generation: float
    tier_class: str  # mid_frontier | fast_high_throughput | heavy_frontier | unknown_gemini | claude | other
    effort: str      # low | medium | high | xhigh | default
    quota_pct: float | None
    quota_resets: str | None
    quota_note: str | None = None


def _parse_quota_pct(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return max(0.0, min(100.0, float(raw)))
    text = str(raw).strip().rstrip("%").strip()
    try:
        return max(0.0, min(100.0, float(text)))
    except ValueError:
        return None


def _classify_slug(slug: str, display_name: str) -> tuple[str, float, str, str] | None:
    low = slug.lower().strip()
    if not low or any(tok in low for tok in _EXCLUDED_TOKENS):
        return None
    eff_match = _EFFORT_RE.search(low)
    effort = eff_match.group(1).lower() if eff_match else "default"
    base = _EFFORT_RE.sub("", low)

    if low.startswith("gemini"):
        provider = "gemini"
        gen_m = _GEMINI_GEN_RE.search(base)
        gen = float(gen_m.group(1)) if gen_m else 0.0
        if any(tok in base for tok in _MID_FRONTIER_TOKENS):
            tier = "mid_frontier"
        elif any(tok in base for tok in _FAST_TOKENS):
            tier = "fast_high_throughput"
        elif any(tok in base for tok in _HEAVY_FRONTIER_TOKENS):
            tier = "heavy_frontier"
        else:
            tier = "unknown_gemini"
        return provider, gen, tier, effort

    if low.startswith("claude"):
        provider = "claude"
        nums = re.findall(r"\d+", base)
        gen = float(f"{nums[0]}.{nums[1]}") if len(nums) >= 2 else (float(nums[0]) if nums else 0.0)
        tier = "claude_heavy" if "opus" in base else "claude_mid"
        return provider, gen, tier, effort

    return None


def parse_live_catalog(catalog: dict[str, Any] | list[dict[str, Any]] | None) -> list[ModelCandidate]:
    """Normalize live `swarm(action='models', all=True)` JSON into typed candidates."""
    if not catalog:
        return []
    candidates: list[ModelCandidate] = []
    if isinstance(catalog, dict) and isinstance(catalog.get("models"), list):
        display_names = catalog.get("display_names") or {}
        quotas = catalog.get("quotas") or {}
        for slug in catalog["models"]:
            if not isinstance(slug, str):
                continue
            disp = str(display_names.get(slug) or slug)
            parsed = _classify_slug(slug, disp)
            if parsed is None:
                continue
            provider, gen, tier, effort = parsed
            q_info = quotas.get(slug) if isinstance(quotas.get(slug), dict) else {}
            candidates.append(ModelCandidate(
                slug=slug,
                display_name=disp,
                provider=provider,
                generation=gen,
                tier_class=tier,
                effort=effort,
                quota_pct=_parse_quota_pct(q_info.get("quota_remaining")),
                quota_resets=q_info.get("quota_resets"),
                quota_note=q_info.get("quota_note"),
            ))
    elif isinstance(catalog, list):
        for row in catalog:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            slug = str(row["id"])
            disp = str(row.get("display_name") or row.get("name") or slug)
            parsed = _classify_slug(slug, disp)
            if parsed is None:
                continue
            provider, gen, tier, effort = parsed
            candidates.append(ModelCandidate(
                slug=slug,
                display_name=disp,
                provider=provider,
                generation=gen,
                tier_class=tier,
                effort=str(row.get("effort") or effort).lower(),
                quota_pct=_parse_quota_pct(row.get("quota_remaining")),
                quota_resets=row.get("quota_resets"),
                quota_note=row.get("quota_note"),
            ))
    return candidates


def _effort_score(effort: str, preferred: str) -> int:
    if preferred == "low":
        order = {"low": 5, "medium": 4, "default": 3, "high": 2, "xhigh": 0}
    elif preferred == "high":
        order = {"high": 5, "medium": 4, "low": 3, "default": 2, "xhigh": 1}
    else:  # default "medium" (Phase 1 empirical winner for heavy_vision)
        order = {"medium": 5, "low": 4, "high": 3, "default": 2, "xhigh": 0}
    return order.get(effort, 1)


def _is_eligible(cand: ModelCandidate, min_quota_pct: float, allow_credits: bool) -> bool:
    if cand.quota_pct is None:
        return True
    if cand.quota_pct >= min_quota_pct:
        return True
    return bool(allow_credits and cand.quota_note)


def _match_override(candidates: list[ModelCandidate], needle: str) -> ModelCandidate | None:
    target = needle.strip().lower()
    for c in candidates:
        if c.slug.lower() == target or c.display_name.lower() == target:
            return c
    return None


def resolve_models(
    catalog: dict[str, Any] | list[dict[str, Any]] | None,
    *,
    heavy_effort: str = DEFAULT_HEAVY_EFFORT,
    fast_effort: str = DEFAULT_FAST_EFFORT,
    min_quota_pct: float = DEFAULT_MIN_QUOTA_PCT,
    heavy_only: bool = False,
    heavy_override: str | None = None,
    fast_override: str | None = None,
    allow_claude_fallback: bool = False,
    allow_credits: bool = False,
) -> dict[str, Any]:
    """Resolve dynamic `heavy_vision`, `fast_vision`, and `fallback_vision` from live agy models."""
    if catalog is None:
        return {
            "mode": "workflow_tiers",
            "quota_status": "unknown",
            "heavy_vision": {"slug": "inherit", "display_name": "Session Active Model (inherit)", "effort": heavy_effort},
            "escalated_heavy_vision": {"slug": "inherit", "display_name": "Session Active Model (inherit)", "effort": "high"},
            "fast_vision": {"slug": "inherit" if heavy_only else "flash", "display_name": "Session Active Model (inherit)" if heavy_only else "Fast Tier (flash)", "effort": fast_effort},
            "fallback_vision": None,
            "quota_resets": None,
            "notes": ["No live swarm catalog supplied; falling back to run_workflow abstract tiers."],
        }

    all_cands = parse_live_catalog(catalog)
    eligible = [c for c in all_cands if _is_eligible(c, min_quota_pct, allow_credits)]
    gemini_ok = [c for c in eligible if c.provider == "gemini"]
    claude_ok = [c for c in eligible if c.provider == "claude"]

    pool = gemini_ok if gemini_ok else (claude_ok if allow_claude_fallback else [])
    if not pool:
        earliest_reset = next((c.quota_resets for c in all_cands if c.provider == "gemini" and c.quota_resets), None)
        return {
            "mode": "swarm_catalog",
            "quota_status": "exhausted",
            "heavy_vision": None,
            "escalated_heavy_vision": None,
            "fast_vision": None,
            "fallback_vision": asdict(claude_ok[0]) if claude_ok else None,
            "quota_resets": earliest_reset,
            "notes": [f"All Gemini vision models are below {min_quota_pct:.0f}% quota; pause cleanly until reset ({earliest_reset})."],
        }

    # Heavy ranking: prefer highest Gemini generation first, then mid_frontier (e.g. Neon) >
    # unknown newer Gemini family > heavy_frontier (Carbon/Argon) > fast_high_throughput, then effort match.
    heavy_tier_rank = {
        "mid_frontier": 4.0,
        "unknown_gemini": 3.5,
        "heavy_frontier": 3.0,
        "fast_high_throughput": 2.0,
        "claude_mid": 1.5,
        "claude_heavy": 1.0,
    }
    fast_tier_rank = {
        "fast_high_throughput": 4.0,
        "mid_frontier": 3.0,
        "unknown_gemini": 2.5,
        "heavy_frontier": 1.5,
        "claude_mid": 1.0,
        "claude_heavy": 0.5,
    }

    def _heavy_key(c: ModelCandidate):
        return (
            1 if c.provider == "gemini" else 0,
            c.generation,
            heavy_tier_rank.get(c.tier_class, 0.0),
            _effort_score(c.effort, heavy_effort),
            c.quota_pct if c.quota_pct is not None else 50.0,
        )

    def _fast_key(c: ModelCandidate):
        return (
            1 if c.provider == "gemini" else 0,
            c.generation,
            fast_tier_rank.get(c.tier_class, 0.0),
            _effort_score(c.effort, fast_effort),
            c.quota_pct if c.quota_pct is not None else 50.0,
        )

    def _escalated_heavy_key(c: ModelCandidate):
        return (
            1 if c.provider == "gemini" else 0,
            c.generation,
            heavy_tier_rank.get(c.tier_class, 0.0),
            _effort_score(c.effort, "high"),
            c.quota_pct if c.quota_pct is not None else 50.0,
        )

    heavy = (_match_override(pool, heavy_override) if heavy_override else None) or max(pool, key=_heavy_key)
    escalated_heavy = max(pool, key=_escalated_heavy_key)
    if heavy_only:
        fast = heavy
    else:
        fast = (_match_override(pool, fast_override) if fast_override else None) or max(pool, key=_fast_key)

    fallback_candidates = [c for c in (gemini_ok + (claude_ok if allow_claude_fallback else [])) if c.slug not in {heavy.slug, fast.slug}]
    fallback = max(fallback_candidates, key=_heavy_key) if fallback_candidates else None

    min_active_q = min(
        (c.quota_pct for c in (heavy, fast) if c.quota_pct is not None),
        default=100.0,
    )
    q_status = "low" if min_active_q < 15.0 else "ok"
    notes: list[str] = []
    if heavy_override and heavy.slug.lower() != heavy_override.lower() and heavy.display_name.lower() != heavy_override.lower():
        notes.append(f"Requested heavy override '{heavy_override}' unavailable/depleted; auto-selected '{heavy.slug}'.")
    if (not heavy_only) and fast_override and fast.slug.lower() != fast_override.lower() and fast.display_name.lower() != fast_override.lower():
        notes.append(f"Requested fast override '{fast_override}' unavailable/depleted; auto-selected '{fast.slug}'.")
    if q_status == "low":
        notes.append(f"Gemini pool quota is low ({min_active_q:.0f}% remaining); consider setting --max-pages to pause cleanly.")

    return {
        "mode": "swarm_catalog",
        "quota_status": q_status,
        "heavy_vision": asdict(heavy),
        "escalated_heavy_vision": asdict(escalated_heavy),
        "fast_vision": asdict(fast),
        "fallback_vision": asdict(fallback) if fallback else None,
        "quota_resets": heavy.quota_resets or fast.quota_resets,
        "eligible_count": len(pool),
        "notes": notes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve heavy_vision and fast_vision models from live agy catalog")
    parser.add_argument("--catalog-json", type=Path, default=None, help="Path to JSON saved from swarm(action='models', all=True)")
    parser.add_argument("--heavy-effort", choices=("low", "medium", "high"), default=DEFAULT_HEAVY_EFFORT)
    parser.add_argument("--fast-effort", choices=("low", "medium", "high"), default=DEFAULT_FAST_EFFORT)
    parser.add_argument("--min-quota-pct", type=float, default=DEFAULT_MIN_QUOTA_PCT)
    parser.add_argument("--heavy-only", action="store_true")
    parser.add_argument("--heavy-override", default=None)
    parser.add_argument("--fast-override", default=None)
    parser.add_argument("--allow-claude-fallback", action="store_true")
    args = parser.parse_args(argv)

    catalog = None
    if args.catalog_json is not None:
        raw = args.catalog_json.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            print("model_selector: catalog JSON exceeds 2 MiB safety cap", file=sys.stderr)
            return 2
        catalog = json.loads(raw.decode("utf-8"))

    result = resolve_models(
        catalog,
        heavy_effort=args.heavy_effort,
        fast_effort=args.fast_effort,
        min_quota_pct=args.min_quota_pct,
        heavy_only=args.heavy_only,
        heavy_override=args.heavy_override,
        fast_override=args.fast_override,
        allow_claude_fallback=args.allow_claude_fallback,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["quota_status"] != "exhausted" else 75


if __name__ == "__main__":
    raise SystemExit(main())

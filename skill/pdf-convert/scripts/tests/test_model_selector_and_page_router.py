"""Unit tests for dynamic agy model discovery (lib/model_selector.py)
and zero-LLM-cost per-page CV complexity routing (lib/page_router.py).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from lib.model_selector import main as selector_main, parse_live_catalog, resolve_models
from lib.page_router import (
    DIGITAL_FAST_DPI,
    ROLE_FAST,
    ROLE_HEAVY,
    STANDARD_DPI,
    classify_page_scaffold,
    group_homogeneous_slices,
)


LIVE_CATALOG_SAMPLE = {
    "models": [
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-medium",
        "gemini-3.8-flash-low",
        "gemini-3.8-flash-medium",
        "gemini-4-argon-medium",
        "gemini-4-carbon-medium",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-pro-orchestrator-neon",
        "gpt-oss-120b-medium",
    ],
    "display_names": {
        "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
        "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
        "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
    },
    "quotas": {
        "gemini-3.8-flash-low": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-3.8-flash-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-argon-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-carbon-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-hydrogen-low": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-hydrogen-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-hydrogen-high": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-hydrogen-xhigh": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-neon-low": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-neon-medium": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-neon-high": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "gemini-4-neon-xhigh": {"quota_remaining": "70%", "quota_resets": "2026-11-29T07:16:12Z"},
        "claude-sonnet-5-5-medium": {"quota_remaining": "22%", "quota_resets": "2026-11-30T07:34:48Z"},
        "claude-opus-5-5-high": {"quota_remaining": "22%", "quota_resets": "2026-11-30T07:34:48Z"},
    },
}


def test_model_selector_picks_neon_medium_and_hydrogen_low_dynamically():
    cands = parse_live_catalog(LIVE_CATALOG_SAMPLE)
    slugs = {c.slug for c in cands}
    # Non-vision orchestrators and gpt-oss excluded automatically
    assert "gemini-pro-orchestrator-neon" not in slugs
    assert "gpt-oss-120b-medium" not in slugs

    res = resolve_models(LIVE_CATALOG_SAMPLE)
    assert res["mode"] == "swarm_catalog"
    assert res["quota_status"] == "ok"
    assert res["heavy_vision"]["slug"] == "gemini-4-neon-medium"
    assert res["escalated_heavy_vision"]["slug"] == "gemini-4-neon-high"
    assert res["fast_vision"]["slug"] == "gemini-4-hydrogen-low"
    assert res["fallback_vision"] is not None
    assert res["fallback_vision"]["slug"] not in {"gemini-4-neon-medium", "gemini-4-hydrogen-low"}

    # --heavy-only forces both roles to Neon Medium
    res_heavy = resolve_models(LIVE_CATALOG_SAMPLE, heavy_only=True)
    assert res_heavy["heavy_vision"]["slug"] == "gemini-4-neon-medium"
    assert res_heavy["fast_vision"]["slug"] == "gemini-4-neon-medium"


def test_model_selector_future_proof_on_new_gemini_generation_and_depleted_quota(tmp_path: Path, capsys):
    # Future Gemini 5 lineup where Neon/Hydrogen no longer exist
    future_catalog = {
        "models": [
            "gemini-5-nova-low",
            "gemini-5-nova-medium",
            "gemini-5-nova-xhigh",
            "gemini-5-helium-low",
            "gemini-5-helium-medium",
            "gemini-4-neon-medium",
        ],
        "display_names": {},
        "quotas": {
            m: {"quota_remaining": "85%", "quota_resets": "2027-06-01T00:00:00Z"}
            for m in (
                "gemini-5-nova-low", "gemini-5-nova-medium", "gemini-5-nova-xhigh",
                "gemini-5-helium-low", "gemini-5-helium-medium", "gemini-4-neon-medium",
            )
        },
    }
    res_future = resolve_models(future_catalog)
    assert res_future["heavy_vision"]["slug"] == "gemini-5-nova-medium"
    assert res_future["fast_vision"]["slug"] == "gemini-5-helium-low"

    # Exhausted Gemini pool -> reports exhausted cleanly without falling back unless opted in
    exhausted_catalog = {
        "models": ["gemini-4-neon-medium", "gemini-4-hydrogen-low", "claude-sonnet-5-5-medium"],
        "display_names": {},
        "quotas": {
            "gemini-4-neon-medium": {"quota_remaining": "0%", "quota_resets": "2026-11-29T12:00:00Z"},
            "gemini-4-hydrogen-low": {"quota_remaining": "2%", "quota_resets": "2026-11-29T12:00:00Z"},
            "claude-sonnet-5-5-medium": {"quota_remaining": "40%", "quota_resets": "2026-11-30T00:00:00Z"},
        },
    }
    res_ex = resolve_models(exhausted_catalog, min_quota_pct=5.0)
    assert res_ex["quota_status"] == "exhausted"
    assert res_ex["heavy_vision"] is None
    assert res_ex["quota_resets"] == "2026-11-29T12:00:00Z"

    # Opt-in Claude fallback uses Claude Sonnet when Gemini pool is empty
    res_fb = resolve_models(exhausted_catalog, min_quota_pct=5.0, allow_claude_fallback=True)
    assert res_fb["quota_status"] == "ok"
    assert res_fb["heavy_vision"]["slug"] == "claude-sonnet-5-5-medium"

    # CLI exits 75 when exhausted and 0 when healthy
    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps(exhausted_catalog), encoding="utf-8")
    assert selector_main(["--catalog-json", str(cat_path)]) == 75
    capsys.readouterr()
    cat_path.write_text(json.dumps(LIVE_CATALOG_SAMPLE), encoding="utf-8")
    assert selector_main(["--catalog-json", str(cat_path)]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["heavy_vision"]["slug"] == "gemini-4-neon-medium"

    # Degraded workflow tier fallback when catalog is None
    res_none = resolve_models(None)
    assert res_none["mode"] == "workflow_tiers"
    assert res_none["heavy_vision"]["slug"] == "inherit"
    assert res_none["fast_vision"]["slug"] == "flash"


def test_page_router_classifies_all_layout_signals_and_groups_homogeneous_slices():
    # 1. Clean digital prose -> fast_vision + 150 DPI fast-path
    r_digital = classify_page_scaffold({
        "page_id": 0, "text_source": "pdf_native", "tables": [], "visual_blobs": [],
        "blocks": [{"type_hint": "text", "box": [0.1, 0.1, 0.9, 0.85]}],
        "lines": [{"text": "Hello", "conf": 1.0}],
    })
    assert r_digital["role"] == ROLE_FAST
    assert r_digital["is_digital_fast_path"] is True
    assert r_digital["recommended_dpi"] == DIGITAL_FAST_DPI

    # 2. Clean scanned prose with high OCR confidence -> fast_vision + 250 DPI
    r_scan_clean = classify_page_scaffold({
        "page_id": 1, "text_source": "rapidocr", "tables": [], "visual_blobs": [],
        "blocks": [{"type_hint": "text", "box": [0.1, 0.1, 0.9, 0.85]}],
        "lines": [{"text": "Line 1", "conf": 0.94}, {"text": "Line 2", "conf": 0.91}],
    })
    assert r_scan_clean["role"] == ROLE_FAST
    assert r_scan_clean["is_digital_fast_path"] is False
    assert r_scan_clean["recommended_dpi"] == STANDARD_DPI

    # 3. Ruled/merged/diagonal table -> heavy_vision
    r_table = classify_page_scaffold({
        "page_id": 2, "text_source": "rapidocr",
        "tables": [{"grid_type": "ruled", "has_diagonal_overlay": True, "cells": [{"rowspan": 2, "colspan": 2}]}],
        "visual_blobs": [], "blocks": [], "lines": [{"text": "x", "conf": 0.95}],
    })
    assert r_table["role"] == ROLE_HEAVY
    assert "diagonal_overlay" in r_table["reasons"] and "merged_cells" in r_table["reasons"]

    # 4. Borderless table or visual blob (logo/stamp) -> heavy_vision
    r_blob = classify_page_scaffold({
        "page_id": 3, "text_source": "pdf_native", "tables": [],
        "visual_blobs": [{"box": [0.1, 0.05, 0.3, 0.15]}], "blocks": [], "lines": [],
    })
    assert r_blob["role"] == ROLE_HEAVY

    # 5. Over-inked smudged scan (ink_projection_fallback) -> heavy_vision
    r_smudge = classify_page_scaffold({
        "page_id": 4, "text_source": "ink_projection_fallback", "tables": [], "visual_blobs": [],
        "blocks": [], "lines": [],
    })
    assert r_smudge["role"] == ROLE_HEAVY

    # 6. Low-confidence RapidOCR -> heavy_vision
    r_lowconf = classify_page_scaffold({
        "page_id": 5, "text_source": "rapidocr", "tables": [], "visual_blobs": [],
        "blocks": [], "lines": [{"text": "blur", "conf": 0.62}, {"text": "blur2", "conf": 0.71}],
    })
    assert r_lowconf["role"] == ROLE_HEAVY

    # 7. Two-column layout -> heavy_vision
    r_twocol = classify_page_scaffold({
        "page_id": 6, "text_source": "pdf_native", "tables": [], "visual_blobs": [],
        "blocks": [
            {"type_hint": "text", "box": [0.08, 0.12, 0.46, 0.85]},
            {"type_hint": "text", "box": [0.52, 0.14, 0.92, 0.84]},
        ],
        "lines": [{"text": "a", "conf": 1.0}],
    })
    assert r_twocol["role"] == ROLE_HEAVY and "multi_column" in r_twocol["reasons"]

    # 8. QA-escalated or --all-neon clean page -> heavy_vision
    r_esc = classify_page_scaffold(
        {"page_id": 7, "text_source": "pdf_native", "tables": [], "visual_blobs": [], "blocks": [], "lines": []},
        escalated=True,
    )
    assert r_esc["role"] == ROLE_HEAVY and "qa_escalated" in r_esc["reasons"]

    # 9. Homogeneous slice grouping never mixes fast and heavy or different DPI buckets
    stream = [
        {"page_id": 0, "role": ROLE_FAST, "recommended_dpi": 250, "is_digital_fast_path": False, "reasons": ["clean"]},
        {"page_id": 1, "role": ROLE_FAST, "recommended_dpi": 250, "is_digital_fast_path": False, "reasons": ["clean"]},
        {"page_id": 2, "role": ROLE_HEAVY, "recommended_dpi": 250, "is_digital_fast_path": False, "reasons": ["tables:1"]},
        {"page_id": 3, "role": ROLE_HEAVY, "recommended_dpi": 250, "is_digital_fast_path": False, "reasons": ["tables:1"]},
        {"page_id": 4, "role": ROLE_HEAVY, "recommended_dpi": 250, "is_digital_fast_path": False, "reasons": ["tables:1"]},
        {"page_id": 5, "role": ROLE_FAST, "recommended_dpi": 150, "is_digital_fast_path": True, "reasons": ["clean_digital_prose"]},
    ]
    slices = group_homogeneous_slices(stream, fast_slice_size=4, heavy_slice_size=2)
    assert [(s["role"], s["page_ids"], s["recommended_dpi"]) for s in slices] == [
        (ROLE_FAST, [0, 1], 250),
        (ROLE_HEAVY, [2, 3], 250),
        (ROLE_HEAVY, [4], 250),
        (ROLE_FAST, [5], 150),
    ]

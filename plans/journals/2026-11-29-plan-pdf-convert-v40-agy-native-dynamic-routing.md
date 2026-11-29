---
title: Plan pdf-convert v4.0 agy-native dynamic routing
date: 2026-11-29
summary: "Planned 5-phase migration of /pdf-convert from Vertex AI to 100% interactive agy quota pool with dynamic model discovery, per-page OpenCV routing, and O(1) disk/RAM batching."
---

# Plan pdf-convert v4.0 agy-native dynamic routing

## What happened
- Completed `/ak-advise` alignment with the owner, clarifying that `/pdf-convert` must run 100% natively inside interactive `agy` on the Google AI Pro/Ultra quota pool with zero Vertex AI, zero external API keys, and zero headless `agy -p` calls (respecting the 2026-11-17 `~/.local/bin/agy` interactive-only lock).
- Authored and validated the 5-phase implementation plan at `plans/261129-0337-pdf-convert-agy-native-dynamic-routing/plan.md` (`ak plan validate`: valid, 44 tasks, 24/24 referenced paths verified).

## Decision
- Phase 1 starts with empirical verification inside `agy` (live `swarm(action="models", all=True)` catalog schema, `run_workflow` tier probe, and a 5-page LandingAI ground-truth benchmark comparing Neon Low/Medium/High vs Hydrogen Low/Medium) before locking default efforts and execution engine.
- Replace hardcoded model strings with a capability-ranked dynamic `lib/model_selector.py` and pair it with a free OpenCV complexity router (`lib/page_router.py`) + `O(1)` slice/part cleanup (`agy_batch_cli.py`, `agy_pdf_workflow.py`).

## Next steps
- Execute `/ak-cook /home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/261129-0337-pdf-convert-agy-native-dynamic-routing/plan.md`.

> Historical work record — not durable authority. Prefer docs/specs/ADRs for current decisions.

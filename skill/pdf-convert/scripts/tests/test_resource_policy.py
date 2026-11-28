from pathlib import Path
import sys

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.resource_policy import (
    CgroupAncestor,
    CgroupMetrics,
    GIB,
    MIB,
    compute_resource_limits,
    estimate_context_budget,
    project_disk_budget,
    reserve_session_launch,
    resource_policy_fingerprint,
    verify_success_metrics,
)


def _safe_limits(**overrides):
    values = {"mem_total": 16 * GIB, "mem_available": 14 * GIB}
    values.update(overrides)
    return compute_resource_limits(**values)


def test_16_gib_host_reserves_six_gib_and_leaves_bounded_worker():
    limits = _safe_limits()
    assert limits.safe
    assert limits.aggregate_memory_max == 10 * GIB
    assert limits.supervisor and limits.supervisor.memory_max == GIB
    assert limits.worker and limits.worker.memory_max == 10 * GIB - GIB - 256 * MIB
    assert limits.worker.memory_high == limits.worker.memory_max * 80 // 100
    assert limits.worker.memory_swap_max == 0
    assert limits.worker.tasks_max == 128
    assert limits.worker.runtime_max_sec == 3 * 60 * 60


@pytest.mark.parametrize("argument", ["cgroup_v2_available", "memory_controller_available", "swap_controller_available"])
def test_missing_required_cgroup_capability_fails_closed(argument):
    assert not _safe_limits(**{argument: False}).safe


def test_low_available_memory_and_low_user_cap_fail_closed():
    assert not _safe_limits(mem_available=7 * GIB).safe
    assert not _safe_limits(user_cap=4 * GIB).safe


def test_frozen_user_cap_stops_when_current_headroom_cannot_hold_worker():
    limits = _safe_limits(user_cap=9 * GIB, frozen_cap=True, mem_available=7 * GIB,
                          ancestors=[CgroupAncestor(16 * GIB, 5 * GIB)])
    assert not limits.safe
    assert "available memory" in (limits.reason or "")
    limits = _safe_limits(user_cap=9 * GIB, frozen_cap=True, mem_available=14 * GIB,
                          ancestors=[CgroupAncestor(16 * GIB, 5 * GIB)])
    assert limits.safe
    assert limits.aggregate_memory_max == 9 * GIB
    assert not _safe_limits(user_cap=9 * GIB, frozen_cap=True,
                            ancestors=[CgroupAncestor(8 * GIB, 1 * GIB)]).safe


def test_frozen_user_cap_still_stops_under_new_host_memory_pressure():
    limits = _safe_limits(user_cap=9 * GIB, frozen_cap=True, mem_available=5 * GIB)
    assert not limits.safe
    assert "available memory" in (limits.reason or "")


def test_frozen_user_cap_stops_when_ancestor_headroom_is_exhausted():
    limits = _safe_limits(user_cap=9 * GIB, frozen_cap=True,
                          ancestors=[CgroupAncestor(16 * GIB, 16 * GIB)])
    assert not limits.safe


def test_operator_cap_can_lower_but_never_raise_the_host_safe_limit():
    assert _safe_limits(user_cap=8 * GIB).aggregate_memory_max == 8 * GIB
    assert _safe_limits(user_cap=100 * GIB).aggregate_memory_max == 10 * GIB


def test_restrictive_ancestor_headroom_is_included_in_aggregate_cap():
    limits = _safe_limits(ancestors=[CgroupAncestor(7 * GIB, GIB)])
    assert limits.safe
    assert limits.aggregate_memory_max == 5 * GIB + 768 * MIB


def test_render_stage_has_its_frozen_task_and_runtime_limits():
    limits = _safe_limits(stage="render")
    assert limits.worker and limits.worker.tasks_max == 64
    assert limits.worker.runtime_max_sec == 30 * 60


def test_context_boundaries_are_inclusive_and_overages_fail():
    assert estimate_context_budget(prompt_utf8_bytes=64 * 1024, png_bytes=32 * MIB,
                                   model_output_bytes=32 * MIB, visual_tokens=64_000).safe
    assert not estimate_context_budget(prompt_utf8_bytes=64 * 1024 + 1, png_bytes=0,
                                       model_output_bytes=0).safe
    assert not estimate_context_budget(prompt_utf8_bytes=0, png_bytes=32 * MIB + 1,
                                       model_output_bytes=0).safe


def test_disk_projection_requires_every_component_and_reserve():
    args = dict(source_snapshot=10, active_slice=20, remaining_page_cap=30, merge_temp=40,
                final_output_cap=50, provenance_state=60, retained_quota=70, recovery_reserve=80)
    assert project_disk_budget(free_bytes=360, **args).safe
    rejected = project_disk_budget(free_bytes=359, **args)
    assert not rejected.safe and rejected.required_bytes == 360


def test_session_launch_is_reserved_before_start_and_stops_at_limit():
    assert reserve_session_launch(used=2, limit=3).remaining_launches == 0
    assert not reserve_session_launch(used=3, limit=3).safe


def test_policy_fingerprint_changes_with_a_session_limit():
    limits = _safe_limits()
    assert resource_policy_fingerprint(limits, session_limits={"per_file": 256}) != (
        resource_policy_fingerprint(limits, session_limits={"per_file": 257})
    )


def test_metrics_require_hard_zero_swap_and_no_oom():
    metrics = CgroupMetrics(1, 10, 10, 0, 0, None, 0, 0)
    assert verify_success_metrics(metrics).safe
    assert not verify_success_metrics(CgroupMetrics(1, 10, 10, 1, 0, None, 0, 0)).safe
    assert not verify_success_metrics(CgroupMetrics(1, 10, 10, 0, 0, None, 0, 1)).safe

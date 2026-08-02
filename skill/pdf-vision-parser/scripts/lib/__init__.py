"""Stable, dependency-light helpers for the PDF vision parser."""

from .resource_policy import (
    CgroupAncestor,
    CgroupMetrics,
    ResourceLimits,
    ServiceLimits,
    compute_resource_limits,
    estimate_context_budget,
    project_disk_budget,
    reserve_session_launch,
    resource_policy_fingerprint,
    verify_success_metrics,
)

__all__ = [
    "CgroupAncestor", "CgroupMetrics", "ResourceLimits", "ServiceLimits",
    "compute_resource_limits", "estimate_context_budget", "project_disk_budget",
    "reserve_session_launch", "resource_policy_fingerprint", "verify_success_metrics",
]

from pathlib import Path
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.resource_policy import CgroupMetrics, ServiceLimits
import lib.resource_service as resource_service
from lib.resource_service import (
    ResourceBackendError,
    assert_current_service,
    assert_owner_quiescent,
    current_cgroup_path,
    parent_unit_properties,
    preflight_resource_backend,
    preflight_vision_sandbox,
    systemd_properties,
    vision_sandbox_properties,
    wait_for_service,
)


def _limits():
    return ServiceLimits(memory_high=80, memory_max=100, memory_swap_max=0, tasks_max=64, runtime_max_sec=30)


def test_required_systemd_properties_use_a_service_cgroup_contract():
    properties = systemd_properties(_limits())
    assert "ExitType=cgroup" in properties
    assert "KillMode=control-group" in properties
    assert "OOMPolicy=kill" in properties
    assert "MemoryHigh=80" in properties
    assert "MemoryMax=100" in properties
    assert "MemorySwapMax=0" in properties
    assert "TasksMax=64" in properties
    assert "RuntimeMaxSec=30" in properties


def test_owner_slice_name_is_flat_and_deterministic():
    first = resource_service._slice_name("1000-owner")
    assert first == resource_service._slice_name("1000-owner")
    assert first.startswith("pdfc") and first.endswith(".slice")
    assert "-" not in first


def test_vision_sandbox_hides_processes_and_user_manager_paths(tmp_path):
    bus = tmp_path / "bus"
    manager = tmp_path / "systemd"
    properties = vision_sandbox_properties(inaccessible_paths=(bus, manager))
    assert "ProtectProc=invisible" in properties
    assert "RestrictAddressFamilies=AF_INET AF_INET6" in properties
    assert f"InaccessiblePaths={bus.resolve()}" in properties
    assert f"InaccessiblePaths={manager.resolve()}" in properties


def test_vision_sandbox_escapes_control_and_specifier_characters(tmp_path):
    unusual = tmp_path / "space %\nname"
    properties = vision_sandbox_properties(read_only_paths=(unusual,))
    value = next(item for item in properties if item.startswith("ReadOnlyPaths="))
    assert "\\x20" in value
    assert "%%" in value
    assert "\\x0a" in value


def test_parent_unit_binding_requires_a_safe_service_name():
    assert parent_unit_properties("pdfc-owner-supervisor.service") == (
        "BindsTo=pdfc-owner-supervisor.service",
        "After=pdfc-owner-supervisor.service",
    )
    with pytest.raises(ValueError):
        parent_unit_properties("pdfc-owner;systemctl.service")


def test_current_service_attestation_checks_identity_and_cap(monkeypatch, tmp_path):
    unit = "pdfc-owner-supervisor.service"
    current = tmp_path / "user.slice" / unit
    current.mkdir(parents=True)
    monkeypatch.setattr(resource_service, "current_cgroup_path", lambda _root: current)
    monkeypatch.setattr(resource_service, "_show_unit", lambda _unit: {
        "ControlGroup": f"/user.slice/{unit}",
    })
    monkeypatch.setattr(resource_service, "read_cgroup_metrics", lambda _path: CgroupMetrics(
        memory_current=10, memory_peak=20, memory_max=100, swap_current=0,
        swap_max=0, swap_peak=0, oom_events=0, oom_kill_events=0,
    ))
    assert assert_current_service(unit, maximum_memory=100, cgroup_root=tmp_path) == current
    with pytest.raises(ResourceBackendError, match="required cap"):
        assert_current_service(unit, maximum_memory=99, cgroup_root=tmp_path)


def test_accepted_nonzero_exit_without_cgroup_sample_fails_closed(monkeypatch, tmp_path):
    state = {
        "ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "7",
        "ControlGroup": "missing", "MemoryPeak": "80", "MemoryMax": "100",
        "MemorySwapMax": "0", "MemorySwapCurrent": "0",
    }
    monkeypatch.setattr(resource_service, "_show_unit", lambda _unit: state)
    result = wait_for_service("pdfc-owner-worker.service", cgroup_root=tmp_path,
                              timeout_sec=0.1, limits=_limits(), acceptable_exit_codes=(7,))
    assert not result.success
    assert not result.metrics_sampled
    assert result.metrics.memory_peak == 80
    assert result.reason == "final cgroup metrics were not sampled"


def test_post_exit_metrics_reject_missing_or_unbounded_manager_limits():
    unsafe = {"MemoryPeak": "80", "MemoryMax": "infinity", "MemorySwapMax": "0", "MemorySwapCurrent": "0"}
    assert resource_service._post_exit_metrics(unsafe, _limits()) is None
    missing_swap = {"MemoryPeak": "80", "MemoryMax": "100", "MemorySwapMax": "0"}
    assert resource_service._post_exit_metrics(missing_swap, _limits()) is None


def test_owner_quiescence_stops_active_sibling_then_fails(monkeypatch):
    commands = []
    active_states = iter(("active", "inactive"))

    def fake_run(command, **_kwargs):
        commands.append(tuple(command))
        if "list-units" in command:
            return SimpleNamespace(returncode=0, stderr="", stdout=(
                "pdfc-owner-supervisor.service loaded active running\n"
                "pdfc-owner-worker.service loaded active running\n"
            ))
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(resource_service.subprocess, "run", fake_run)
    monkeypatch.setattr(resource_service, "_show_unit", lambda _unit: {"ActiveState": next(active_states)})
    with pytest.raises(ResourceBackendError, match="active sibling"):
        assert_owner_quiescent("owner")
    assert (resource_service.SYSTEMCTL, "--user", "stop", "--no-block",
            "pdfc-owner-worker.service") in commands


def test_orphan_sweep_rejects_a_lease_for_another_owner():
    with pytest.raises(ValueError, match="does not match"):
        resource_service.sweep_orphaned_units("owner", {"owner": "other"})


def test_orphan_sweep_waits_for_service_and_slice_cgroups(monkeypatch, tmp_path):
    worker_cgroup = tmp_path / "worker"
    slice_cgroup = tmp_path / "slice"
    stopped = []
    observed = {}
    units = iter((("pdfc-owner-worker.service",), ()))

    monkeypatch.setattr(resource_service, "_owned_units", lambda _owner: next(units))
    monkeypatch.setattr(
        resource_service,
        "_unit_cgroup_path",
        lambda unit: slice_cgroup if unit.endswith(".slice") else worker_cgroup,
    )
    monkeypatch.setattr(resource_service, "stop_and_unload_service", lambda unit: stopped.append(unit))
    monkeypatch.setattr(resource_service, "stop_owner_slice", lambda owner: stopped.append(f"{owner}.slice"))

    def wait(paths, _deadline):
        observed["paths"] = paths
        return True

    monkeypatch.setattr(resource_service, "_wait_for_paths_empty", wait)
    assert resource_service.sweep_orphaned_units("owner") == ("pdfc-owner-worker.service",)
    assert stopped == ["pdfc-owner-worker.service", "owner.slice"]
    assert observed["paths"] == (worker_cgroup, slice_cgroup)


def test_service_handoff_timeout_reaps_launcher(monkeypatch):
    launcher = subprocess.Popen(["/bin/sleep", "30"])
    monkeypatch.setattr(resource_service, "LAUNCH_HANDOFF_TIMEOUT", 0.01)
    monkeypatch.setattr(resource_service, "LAUNCH_REAP_TIMEOUT", 0.2)
    monkeypatch.setattr(resource_service, "stop_and_unload_service", lambda _unit: None)

    with pytest.raises(subprocess.TimeoutExpired):
        resource_service._run_started_service(
            launcher, "pdfc-owner-worker.service", _limits()
        )

    assert launcher.poll() is not None


def test_preflight_fails_closed_when_systemd_run_is_unavailable():
    result = preflight_resource_backend(_limits(), systemd_run="pdfc-systemd-run-does-not-exist", raise_on_failure=False)
    assert not result.safe
    assert result.reason == "systemd-run is unavailable"


def test_current_cgroup_path_resolves_under_the_v2_root():
    path = current_cgroup_path()
    assert str(path).startswith("/sys/fs/cgroup")


# Probing with a byte-sized cap makes the kernel OOM-kill the probe on purpose, which the
# desktop surfaces as a misleading "device memory is nearly full" alert. Opt in explicitly.
@pytest.mark.skipif(
    shutil.which("systemd-run") is None or os.environ.get("PDFC_OOM_PROBE") != "1",
    reason="destructive memcg OOM probe; run explicitly with PDFC_OOM_PROBE=1",
)
def test_real_preflight_is_safe_or_returns_an_actionable_fail_closed_reason():
    result = preflight_resource_backend(_limits(), raise_on_failure=False)
    assert result.safe or result.reason


@pytest.mark.skipif(shutil.which("systemd-run") is None, reason="systemd-run is unavailable")
def test_real_vision_sandbox_blocks_user_manager_escape():
    result = preflight_vision_sandbox(raise_on_failure=False)
    assert result.safe, result.reason

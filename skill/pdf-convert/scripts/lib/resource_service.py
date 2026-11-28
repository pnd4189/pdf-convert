"""Fail-closed systemd transient-service contract and cgroup lifecycle helpers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Sequence

from .resource_policy import (CgroupAncestor, CgroupMetrics, GIB, MIB, SUPERVISOR_HIGH,
                              ServiceLimits, read_cgroup_metrics, verify_success_metrics)
@dataclass(frozen=True)
class PreflightResult:
    safe: bool
    reason: str | None
    cgroup_path: Path | None = None
class ResourceBackendError(RuntimeError):
    """Raised when the host cannot prove its required resource boundary."""
@dataclass(frozen=True)
class ServiceResult:
    unit: str
    result: str
    exit_status: int | None
    cgroup_path: Path
    metrics: CgroupMetrics
    success: bool
    cgroup_empty: bool
    reason: str | None = None
    metrics_sampled: bool = False
REQUIRED_CGROUP_FILES = ("memory.current", "memory.max", "memory.peak", "memory.events",
                          "memory.swap.current", "memory.swap.max")
SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
LAUNCH_HANDOFF_TIMEOUT = 15.0
LAUNCH_REAP_TIMEOUT = 2.0
_OWNER_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
_OWNER_SLICE_RE = re.compile(r"pdfc[0-9a-f]{24}\.slice")
_SERVICE_UNIT_RE = re.compile(r"[a-z0-9][a-z0-9_.@-]{0,62}\.service")
def _supervisor_limits() -> ServiceLimits:
    return ServiceLimits(SUPERVISOR_HIGH, GIB, 0, 64, 72 * 60 * 60)
def _number(value: object) -> int:
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    scale = {"k": 1024, "m": MIB, "g": GIB}.get(text[-1:], 1)
    return int(text[:-1] if scale != 1 else text) * scale
def _seconds(value: object) -> int:
    text = str(value).strip().lower()
    scale = {"m": 60, "h": 3600}.get(text[-1:], 1)
    return int(text[:-1] if scale != 1 else text) * scale


def _coerce_limits(limits: ServiceLimits | object, *, supervisor: bool = False) -> ServiceLimits:
    if isinstance(limits, ServiceLimits):
        result = limits
    elif isinstance(limits, dict):
        try:
            result = ServiceLimits(_number(limits["MemoryHigh"]), _number(limits["MemoryMax"]),
                                   _number(limits["MemorySwapMax"]), _number(limits["TasksMax"]),
                                   _seconds(limits["RuntimeMaxSec"]))
        except (KeyError, ValueError) as error:
            raise ValueError("resource limit mapping must include finite memory, swap, task, and runtime caps") from error
    else:
        result = getattr(limits, "supervisor" if supervisor else "worker", None)
    if not isinstance(result, ServiceLimits) or result.memory_max <= 0 or result.memory_high <= 0:
        raise ValueError("a finite resource service limit is required")
    if result.memory_swap_max != 0 or result.memory_high > result.memory_max:
        raise ValueError("resource limits must enforce zero swap and MemoryHigh <= MemoryMax")
    return result
def _owned_unit(owner: str, unit: str) -> str:
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError("owner must be a short lowercase ASCII token")
    suffix = unit.removesuffix(".service")
    prefix = f"pdfc-{owner}-"
    if suffix.startswith(prefix):
        return f"{suffix}.service"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,45}", suffix):
        raise ValueError("unit must be a short lowercase ASCII token")
    return f"{prefix}{suffix}.service"
def systemd_properties(limits: ServiceLimits) -> tuple[str, ...]:
    """Properties that must be accepted for every capped supervisor or worker."""
    return ("ExitType=cgroup", "KillMode=control-group", "OOMPolicy=kill", f"MemoryHigh={limits.memory_high}",
            f"MemoryMax={limits.memory_max}", "MemorySwapMax=0", f"TasksMax={limits.tasks_max}", f"RuntimeMaxSec={limits.runtime_max_sec}")


def parent_unit_properties(parent_unit: str) -> tuple[str, str]:
    """Bind a worker to one validated supervisor service unit."""
    if not _SERVICE_UNIT_RE.fullmatch(parent_unit):
        raise ValueError("parent unit must be a lowercase ASCII .service name")
    return (f"BindsTo={parent_unit}", f"After={parent_unit}")


def vision_sandbox_properties(*, read_only_paths: Sequence[Path] = (), read_write_paths: Sequence[Path] = (),
                              bind_read_only_paths: Sequence[Path] = (), inaccessible_paths: Sequence[Path] = ()) -> tuple[str, ...]:
    """Return the required filesystem/process boundary for an untrusted agy worker."""
    properties = [
        "ProtectSystem=strict", "ProtectHome=tmpfs", "PrivateTmp=yes",
        "NoNewPrivileges=yes", "ProtectKernelTunables=yes", "ProtectControlGroups=yes",
        "ProtectProc=invisible", "RestrictAddressFamilies=AF_INET AF_INET6",
        "RestrictSUIDSGID=yes", "LockPersonality=yes", "UMask=0077",
    ]
    def escaped(path: Path) -> str:
        value = str(Path(path).resolve())
        result = []
        for character in value:
            if character == "%":
                result.append("%%")
            elif character == "\\" or character.isspace() or ord(character) < 32 or ord(character) == 127:
                result.extend(f"\\x{byte:02x}" for byte in character.encode("utf-8"))
            else:
                result.append(character)
        return "".join(result)
    for path in read_only_paths:
        properties.append(f"ReadOnlyPaths={escaped(path)}")
    for path in read_write_paths:
        properties.append(f"ReadWritePaths={escaped(path)}")
    for path in bind_read_only_paths:
        properties.append(f"BindReadOnlyPaths={escaped(path)}")
    for path in inaccessible_paths:
        properties.append(f"InaccessiblePaths={escaped(path)}")
    return tuple(properties)
def current_cgroup_path(cgroup_root: Path = Path("/sys/fs/cgroup")) -> Path:
    for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
        hierarchy, controllers, path = line.split(":", 2)
        if hierarchy == "0" and not controllers:
            return cgroup_root / path.lstrip("/")
    raise RuntimeError("current process is not in a cgroup v2 hierarchy")


def current_memory_ancestors(cgroup_root: Path = Path("/sys/fs/cgroup")) -> tuple[CgroupAncestor, ...]:
    """Return finite/effective parent evidence for sibling worker sizing."""
    current = current_cgroup_path(cgroup_root).parent
    root = cgroup_root.resolve()
    ancestors: list[CgroupAncestor] = []
    while current == root or root in current.parents:
        max_path = current / "memory.max"
        current_path = current / "memory.current"
        if not max_path.is_file() or not current_path.is_file():
            if current == root:
                break
            raise ResourceBackendError(f"missing ancestor memory accounting: {current}")
        raw_max = max_path.read_text(encoding="ascii").strip()
        memory_max = None if raw_max == "max" else int(raw_max)
        # The pdf-convert owner slice is the cap being recomputed. Feeding it
        # back into the next stage would subtract the guard band repeatedly
        # and ratchet the cap downward once per slice.
        if not _OWNER_SLICE_RE.fullmatch(current.name):
            ancestors.append(CgroupAncestor(memory_max=memory_max,
                                            memory_current=int(current_path.read_text(encoding="ascii").strip())))
        if current == root:
            break
        current = current.parent
    return tuple(ancestors)
def _has_cgroup_accounting(cgroup_path: Path) -> bool:
    return cgroup_path.is_dir() and all((cgroup_path / name).is_file() for name in REQUIRED_CGROUP_FILES)
def preflight_resource_backend(limits: ServiceLimits | None = None, *, systemd_run: str = SYSTEMD_RUN,
                               cgroup_root: Path = Path("/sys/fs/cgroup"), raise_on_failure: bool = True) -> PreflightResult:
    """Probe the real user manager; any missing capability is an unsafe result."""
    limits = _coerce_limits(limits or _supervisor_limits())
    def finish(result: PreflightResult) -> PreflightResult:
        if raise_on_failure and not result.safe:
            raise ResourceBackendError(result.reason or "resource backend preflight failed")
        return result
    binary = shutil.which(systemd_run)
    if binary is None:
        return finish(PreflightResult(False, "systemd-run is unavailable"))
    try:
        cgroup_path = current_cgroup_path(cgroup_root)
    except (OSError, RuntimeError, ValueError) as error:
        return finish(PreflightResult(False, f"cannot resolve cgroup v2 path: {error}"))
    if not _has_cgroup_accounting(cgroup_path):
        return finish(PreflightResult(False, "required cgroup memory accounting files are unavailable", cgroup_path))
    unit = f"pdfc-preflight-{uuid.uuid4().hex[:12]}.service"
    command = [binary, "--user", "--service-type=exec", "--quiet", "--wait", f"--unit={unit}"]
    command.extend(f"--property={item}" for item in systemd_properties(limits))
    command.extend(["--", "/usr/bin/true"])
    try:
        completed = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return finish(PreflightResult(False, f"systemd resource probe failed: {error}", cgroup_path))
    finally:
        for cleanup in ((SYSTEMCTL, "--user", "stop", unit),
                        (SYSTEMCTL, "--user", "reset-failed", unit)):
            subprocess.run(cleanup, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=False)
    if completed.returncode:
        detail = completed.stderr.strip()[:300] or f"exit status {completed.returncode}"
        return finish(PreflightResult(False, f"systemd rejected required resource properties: {detail}", cgroup_path))
    return finish(PreflightResult(True, None, cgroup_path))
def _slice_name(owner: str) -> str:
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError("owner must be a short lowercase ASCII token")
    digest = hashlib.sha256(owner.encode("ascii")).hexdigest()[:24]
    return f"pdfc{digest}.slice"


def _ensure_owner_slice(owner: str, limits: ServiceLimits, aggregate_memory_max: int | None = None) -> str:
    """Create the owner slice and apply its aggregate cap before a worker starts."""
    name = _slice_name(owner)
    aggregate = aggregate_memory_max or limits.memory_max
    if aggregate < limits.memory_max:
        raise ValueError("aggregate slice cap must contain the service cap")
    memory_high = aggregate * 80 // 100
    tasks_max = max(limits.tasks_max, 128)
    completed = subprocess.run(
        [SYSTEMCTL, "--user", "set-property", "--runtime", name,
         f"MemoryHigh={memory_high}", f"MemoryMax={aggregate}",
         "MemorySwapMax=0", f"TasksMax={tasks_max}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=5, check=False,
    )
    if completed.returncode:
        raise ResourceBackendError(completed.stderr.strip() or f"cannot cap owner slice {name}")
    shown = subprocess.run(
        [SYSTEMCTL, "--user", "show", name, "-p", "MemoryHigh", "-p", "MemoryMax",
         "-p", "MemorySwapMax", "-p", "TasksMax", "--no-page"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=5, check=False,
    )
    expected = (f"MemoryHigh={memory_high}", f"MemoryMax={aggregate}",
                "MemorySwapMax=0", f"TasksMax={tasks_max}")
    if shown.returncode or any(value not in shown.stdout for value in expected):
        raise ResourceBackendError(f"owner slice cap could not be verified: {name}")
    return name


def start_service(unit: str, command: Sequence[str], limits: ServiceLimits, *, cwd: Path,
                  owner: str | None = None, env: dict[str, str] | None = None,
                  extra_properties: Sequence[str] = (), aggregate_memory_max: int | None = None) -> subprocess.Popen[bytes]:
    """Start a transient service without auto-collection so metrics remain readable."""
    if not unit.endswith(".service") or not command or not cwd.is_dir():
        raise ValueError("invalid service launch contract")
    if owner:
        slice_name = _ensure_owner_slice(owner, limits, aggregate_memory_max)
    else:
        slice_name = None
    argv = [SYSTEMD_RUN, "--user", "--service-type=exec", "--quiet", f"--unit={unit}",
            f"--working-directory={cwd}"]
    if slice_name:
        argv.append(f"--property=Slice={slice_name}")
    for key, value in (env or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"invalid service environment key: {key}")
        argv.append(f"--setenv={key}={value}")
    argv.extend(f"--property={item}" for item in systemd_properties(limits))
    argv.extend(f"--property={item}" for item in extra_properties)
    if not command:
        raise ValueError("service command cannot be empty")
    # Keep a very short-lived command in its cgroup long enough to sample the
    # enforced memory/swap counters. Arguments remain positional; no caller
    # text is interpolated into the shell program.
    wrapper = ["/bin/sh", "-c", '"$@"; status=$?; /bin/sleep 0.25; exit "$status"',
               "pdf-convert-service", *command]
    argv.extend(["--", *wrapper])
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
def launch_supervisor_service(command: Sequence[str], owner: str, limits: ServiceLimits | object, *,
                              env: dict[str, str] | None = None,
                              aggregate_memory_max: int | None = None) -> ServiceResult:
    """Launch the capped controller as a service; never exec it in the caller cgroup."""
    unit = _owned_unit(owner, "supervisor")
    service_limits = _coerce_limits(limits, supervisor=True)
    try:
        return _run_started_service(
            start_service(unit, command, service_limits, cwd=Path.cwd(), owner=owner, env=env,
                          aggregate_memory_max=aggregate_memory_max or service_limits.memory_max + 256 * MIB),
            unit, service_limits,
        )
    finally:
        stop_owner_slice(owner)
def _show_unit(unit: str) -> dict[str, str]:
    fields = "ActiveState,SubState,Result,ExecMainStatus,ControlGroup,MemoryPeak,MemoryMax,MemorySwapMax,MemorySwapCurrent"
    completed = subprocess.run([SYSTEMCTL, "--user", "show", unit, f"--property={fields}", "--no-page"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, check=False)
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or f"cannot inspect {unit}")
    return dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)


def assert_current_service(unit: str, *, maximum_memory: int,
                           cgroup_root: Path = Path("/sys/fs/cgroup")) -> Path:
    """Prove that the current controller is inside the expected capped service."""
    if not _SERVICE_UNIT_RE.fullmatch(unit) or maximum_memory <= 0:
        raise ValueError("current-service attestation requires a safe unit and memory cap")
    current = current_cgroup_path(cgroup_root)
    state = _show_unit(unit)
    control_group = state.get("ControlGroup", "").lstrip("/")
    expected = (cgroup_root / control_group).resolve(strict=False) if control_group else None
    if current.name != unit or expected != current.resolve(strict=False):
        raise ResourceBackendError(f"current process is not running in {unit}")
    try:
        metrics = read_cgroup_metrics(current)
    except (OSError, ValueError) as error:
        raise ResourceBackendError(f"cannot inspect current service cgroup: {error}") from error
    if (metrics.memory_max is None or metrics.memory_max > maximum_memory
            or metrics.swap_max != 0 or metrics.swap_current != 0
            or metrics.oom_events or metrics.oom_kill_events):
        raise ResourceBackendError(f"current service does not enforce the required cap: {unit}")
    return current
def _systemd_number(value: str | None) -> int | None:
    if value is None or value.strip().lower() in {"", "infinity", "max", "[not set]"}:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _post_exit_metrics(state: dict[str, str], limits: ServiceLimits) -> CgroupMetrics | None:
    """Convert retained manager accounting into bounded evidence after cgroup GC."""
    memory_max = _systemd_number(state.get("MemoryMax"))
    memory_peak = _systemd_number(state.get("MemoryPeak"))
    swap_max = _systemd_number(state.get("MemorySwapMax"))
    swap_current = _systemd_number(state.get("MemorySwapCurrent"))
    if memory_max is None or memory_peak is None or swap_max != 0 or swap_current != 0:
        return None
    if memory_max <= 0 or memory_max > limits.memory_max or memory_peak > memory_max:
        return None
    return CgroupMetrics(0, memory_peak, memory_max, swap_current, swap_max, None, 0, 0)


def _acceptable_exit(state: dict[str, str], status: int | None, acceptable: Sequence[int]) -> bool:
    if status is None or status not in acceptable:
        return False
    result = state.get("Result")
    return result == "success" or (result == "exit-code" and status != 0)


def wait_for_service(unit: str, *, cgroup_root: Path = Path("/sys/fs/cgroup"), timeout_sec: float = 60.0,
                     limits: ServiceLimits | None = None,
                     acceptable_exit_codes: Sequence[int] = (0,)) -> ServiceResult:
    """Wait until systemd and the service cgroup are both terminal, then collect evidence."""
    deadline = time.monotonic() + timeout_sec
    last_metrics: CgroupMetrics | None = None
    last_cgroup: Path | None = None
    observed_state: dict[str, str] = {}
    while time.monotonic() < deadline:
        state = _show_unit(unit)
        for key, value in state.items():
            if value not in {"", "[not set]", "infinity"}:
                observed_state[key] = value
        control_group = state.get("ControlGroup", "").lstrip("/")
        cgroup_path = cgroup_root / control_group if control_group else None
        if cgroup_path is not None and cgroup_path.is_dir():
            last_cgroup = cgroup_path
            try:
                last_metrics = read_cgroup_metrics(cgroup_path)
            except (OSError, ValueError):
                pass
            terminal = state.get("ActiveState") in {"inactive", "failed"} or (
                state.get("ActiveState") == "active" and state.get("SubState") == "exited"
            )
            if terminal:
                processes = (cgroup_path / "cgroup.procs").read_text().strip()
                if not processes:
                    break
        elif (state.get("ActiveState") in {"inactive", "failed"}
              or (state.get("ActiveState") == "active" and state.get("SubState") == "exited")):
            # systemd removes transient cgroups immediately after a short
            # command exits.  The previous sample plus the enforced unit
            # properties are the bounded evidence; never spin on /sys/fs/cgroup.
            break
        time.sleep(0.1)
    else:
        raise TimeoutError(f"service cgroup did not become empty: {unit}")
    state = {**observed_state, **state}
    for key in ("MemoryPeak", "MemoryMax", "MemorySwapMax", "MemorySwapCurrent"):
        if state.get(key) in {"", "[not set]", "infinity"} and key in observed_state:
            state[key] = observed_state[key]
    status = state.get("ExecMainStatus")
    service_limits = limits or ServiceLimits(0, 0, 0, 0, 0)
    metrics = last_metrics or _post_exit_metrics(state, service_limits)
    if metrics is None:
        metrics = CgroupMetrics(0, None, None, 0, None, None, 0, 0)
    checked = verify_success_metrics(metrics)
    sampled = last_metrics is not None
    exit_status = int(status) if status is not None else None
    success = _acceptable_exit(state, exit_status, acceptable_exit_codes) and checked.safe and sampled
    if checked.safe and not sampled:
        checked = type(checked)(False, "final cgroup metrics were not sampled")
    return ServiceResult(unit, state.get("Result", "unknown"), int(status) if status else None,
                         last_cgroup or cgroup_root, metrics, success, True, checked.reason, sampled)
def _run_started_service(launcher: subprocess.Popen[bytes], unit: str, limits: ServiceLimits,
                         acceptable_exit_codes: Sequence[int] = (0,)) -> ServiceResult:
    """Confirm handoff, then wait for the full cgroup rather than just systemd-run."""
    try:
        launcher.wait(timeout=LAUNCH_HANDOFF_TIMEOUT)
        if launcher.returncode:
            detail = (launcher.stderr.read() if launcher.stderr else b"").decode(errors="replace")[:500]
            # DEBUG: log the full argv that was used
            import os
            with open("/tmp/systemd-run-debug.log", "a") as df:
                df.write(f"[{time.strftime('%F %T')}] FAIL launch {unit}: {detail}\n")
                df.write(f"  argv: {launcher.args}\n")
            raise ResourceBackendError(f"systemd failed to launch {unit}: {detail}")
        return wait_for_service(unit, timeout_sec=limits.runtime_max_sec + 60, limits=limits,
                                acceptable_exit_codes=acceptable_exit_codes)
    finally:
        try:
            if launcher.poll() is None:
                launcher.terminate()
                try:
                    launcher.wait(timeout=LAUNCH_REAP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    launcher.kill()
                    launcher.wait(timeout=LAUNCH_REAP_TIMEOUT)
        finally:
            stop_and_unload_service(unit)


def run_in_service(command: Sequence[str], unit: str, owner: str, limits: ServiceLimits | object, *,
                   cwd: Path | None = None, env: dict[str, str] | None = None,
                   extra_properties: Sequence[str] = (), aggregate_memory_max: int | None = None,
                   acceptable_exit_codes: Sequence[int] = (0,)) -> ServiceResult:
    """Run one worker in an owned service and retain metrics until cleanup completes."""
    owned_unit = _owned_unit(owner, unit)
    service_limits = _coerce_limits(limits)
    return _run_started_service(
        start_service(owned_unit, command, service_limits, cwd=cwd or Path.cwd(), owner=owner,
                      env=env, extra_properties=extra_properties,
                      aggregate_memory_max=aggregate_memory_max),
        owned_unit, service_limits, acceptable_exit_codes,
    )


def preflight_vision_sandbox(*, raise_on_failure: bool = True) -> PreflightResult:
    """Prove that a vision worker cannot create a sibling user service."""
    owner = f"sandbox-{uuid.uuid4().hex[:10]}"
    escape_unit = f"pdfc-escape-probe-{uuid.uuid4().hex[:10]}.service"
    limits = _supervisor_limits()

    def finish(result: PreflightResult) -> PreflightResult:
        if raise_on_failure and not result.safe:
            raise ResourceBackendError(result.reason or "vision sandbox preflight failed")
        return result

    try:
        result = run_in_service(
            [SYSTEMD_RUN, "--user", f"--unit={escape_unit}", "--", "/bin/sleep", "30"],
            "vision-sandbox-probe", owner, limits, cwd=Path.cwd(),
            env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/dev/null"},
            extra_properties=vision_sandbox_properties(),
            aggregate_memory_max=limits.memory_max + 256 * MIB,
        )
        escaped_state = _show_unit(escape_unit)
        escaped = escaped_state.get("ActiveState") in {
            "active", "activating", "deactivating", "reloading"
        }
        safe = (not result.success and result.exit_status not in {None, 0}
                and result.metrics_sampled and result.cgroup_empty and not escaped)
        reason = None if safe else "vision worker can reach the user manager or sandbox evidence is incomplete"
        return finish(PreflightResult(safe, reason, result.cgroup_path))
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        return finish(PreflightResult(False, f"vision sandbox probe failed: {error}"))
    finally:
        stop_and_unload_service(escape_unit)
        stop_owner_slice(owner)


_ACTIVE_STATES = {"active", "activating", "deactivating", "reloading"}
_OWNER_QUIESCENCE_TIMEOUT = 15.0


def _unit_cgroup_path(unit: str, *, cgroup_root: Path = Path("/sys/fs/cgroup")) -> Path | None:
    """Resolve a unit's cgroup without guessing a path from its unit name."""
    try:
        state = _show_unit(unit)
    except RuntimeError:
        return None
    control_group = state.get("ControlGroup", "").lstrip("/")
    return cgroup_root / control_group if control_group else None


def _cgroup_path_from_state(state: dict[str, str], *, cgroup_root: Path = Path("/sys/fs/cgroup")) -> Path | None:
    control_group = state.get("ControlGroup", "").lstrip("/")
    return cgroup_root / control_group if control_group else None


def _cgroup_empty(path: Path | None) -> bool:
    if path is None or not path.exists():
        return True
    try:
        return not (path / "cgroup.procs").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return False


def _owned_units(owner: str) -> tuple[str, ...]:
    prefix = f"pdfc-{owner}-"
    listed = subprocess.run(
        [SYSTEMCTL, "--user", "list-units", f"{prefix}*", "--all", "--no-legend", "--plain"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=5, check=False,
    )
    if listed.returncode:
        raise ResourceBackendError(listed.stderr.strip() or "cannot list owner service units")
    return tuple(
        fields[0] for line in listed.stdout.splitlines()
        if (fields := line.split())
        and fields[0].startswith(prefix)
        and _SERVICE_UNIT_RE.fullmatch(fields[0])
    )


def _wait_for_paths_empty(paths: tuple[Path, ...], deadline: float) -> bool:
    while time.monotonic() < deadline:
        if all(_cgroup_empty(path) for path in paths):
            return True
        time.sleep(0.1)
    return all(_cgroup_empty(path) for path in paths)


def assert_owner_quiescent(owner: str) -> None:
    """Refuse a new stage when another owned worker was still active."""
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError("owner must be a short lowercase ASCII token")
    prefix = f"pdfc-{owner}-"
    siblings = []
    cgroup_paths: list[Path] = []
    for unit in _owned_units(owner):
        if unit == f"{prefix}supervisor.service" or not _SERVICE_UNIT_RE.fullmatch(unit):
            continue
        unit_state = _show_unit(unit)
        if (unit_state.get("ActiveState") in _ACTIVE_STATES
                and unit_state.get("SubState") != "exited"):
            siblings.append(unit)
            cgroup_path = _cgroup_path_from_state(unit_state)
            if cgroup_path is not None:
                cgroup_paths.append(cgroup_path)
    for unit in siblings:
        stop_and_unload_service(unit)
    if siblings:
        if not _wait_for_paths_empty(tuple(cgroup_paths), time.monotonic() + _OWNER_QUIESCENCE_TIMEOUT):
            raise ResourceBackendError("owner sibling cgroups did not become empty")
        detail = ", ".join(siblings)
        raise ResourceBackendError(f"owner still had active sibling service units: {detail}")


ensure_owner_quiescent = assert_owner_quiescent
def sweep_orphaned_units(owner: str, lease: object | None = None, *, lease_path: Path | None = None) -> tuple[str, ...]:
    """Stop only units whose prefix and lease owner prove they belong to this owner."""
    if lease_path is not None:
        if not lease_path.exists():
            return ()
        if lease_path.is_symlink() or lease_path.stat().st_size > 64 * 1024:
            raise ValueError("orphan lease is symlinked or exceeds its byte bound")
        try:
            with lease_path.open("rb") as stream:
                raw = stream.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError("orphan lease exceeds its byte bound")
            lease = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"orphan lease is invalid: {error}") from error
        if not isinstance(lease, dict):
            raise ValueError("orphan lease must be a JSON object")
    lease_owner = lease.get("owner") if isinstance(lease, dict) else getattr(lease, "owner", None)
    if lease_owner is not None and lease_owner != owner:
        raise ValueError("orphan lease owner does not match the requested owner")
    target_owner = owner
    if not _OWNER_RE.fullmatch(target_owner):
        raise ValueError("orphan sweep requires an owner-scoped lease")
    units = _owned_units(target_owner)
    cgroup_paths = tuple(path for unit in units if (path := _unit_cgroup_path(unit)) is not None)
    slice_path = _unit_cgroup_path(_slice_name(target_owner))
    for unit in units:
        stop_and_unload_service(unit)
    stop_owner_slice(target_owner)
    if not _wait_for_paths_empty(cgroup_paths + ((slice_path,) if slice_path else ()),
                                 time.monotonic() + _OWNER_QUIESCENCE_TIMEOUT):
        raise ResourceBackendError(f"orphaned owner cgroups did not become empty: {target_owner}")
    if _owned_units(target_owner):
        raise ResourceBackendError(f"owned transient units remain after orphan sweep: {target_owner}")
    return units


def stop_owner_slice(owner: str) -> None:
    """Stop the exact owner slice after all owned services have completed."""
    name = _slice_name(owner)
    completed = subprocess.run([SYSTEMCTL, "--user", "stop", "--no-block", name], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=5, check=False)
    if completed.returncode and "not loaded" not in completed.stderr.lower():
        raise ResourceBackendError(completed.stderr.strip() or f"cannot stop owner slice {name}")
def stop_and_unload_service(unit: str) -> None:
    """Request control-group cleanup only after callers have collected their evidence."""
    for command in ((SYSTEMCTL, "--user", "stop", "--no-block", unit),
                    (SYSTEMCTL, "--user", "reset-failed", unit)):
        try:
            completed = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, timeout=5, check=False)
        except subprocess.TimeoutExpired as error:
            raise ResourceBackendError(f"systemd cleanup timed out for {unit}") from error
        if completed.returncode and "not loaded" not in completed.stderr.lower():
            raise ResourceBackendError(completed.stderr.strip() or f"cannot clean up {unit}")
def stop_unit(unit: str) -> None:
    """Compatibility entry point for signal handlers and owner recovery."""
    stop_and_unload_service(unit)

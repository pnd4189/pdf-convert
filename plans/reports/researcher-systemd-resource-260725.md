# Systemd Resource Containment Research

## Verdict

Ranked recommendation:

1. Keep the transient `systemd-run --user --scope` wrapper for `agy`, but make the batch path fail closed if the user systemd manager or cgroup v2 memory controller is unavailable.
2. Use `MemoryHigh`, `MemoryMax`, `MemorySwapMax=0`, `TasksMax`, and `RuntimeMaxSec` on the transient unit.
3. Do not rely on the current uncapped fallback in the `agy` shim or the batch wrapper for unattended runs.

This is the best architectural fit for the current repo because the code already runs each `agy` invocation in a transient scope, and scope units naturally contain the whole process tree in one cgroup.

## Evidence

Local host facts:

- `systemd 255` is installed.
- `/sys/fs/cgroup` is `cgroup2fs`.
- Controllers include `memory` and `pids`.
- `systemd-run --user --scope` works on this host.

Repo facts:

- `run-folder.sh` currently probes `systemd-run` and falls back to uncapped execution if the probe fails: [`run-folder.sh:91-100`](/home/dung/VIBE_CODING/1.%20OTHERS/pdf-convert/run-folder.sh#L91-L100).
- The batch wrapper runs `agy` through `mem_scope` for the vision step: [`run-folder.sh:150-157`](/home/dung/VIBE_CODING/1.%20OTHERS/pdf-convert/run-folder.sh#L150-L157).
- The installed `agy` shim also falls back to uncapped execution if its own `systemd-run` probe fails: [`/home/dung/.local/bin/agy:11-19`](/home/dung/.local/bin/agy#L11-L19).

Systemd docs used:

- `systemd-run(1)`: `--scope`, `--property`, `--slice`, `--quiet`.
- `systemd.scope(5)`: scope units are for externally created processes; `RuntimeMaxSec=` is supported.
- `systemd.resource-control(5)`: `MemoryHigh=` is the main throttle, `MemoryMax=` is the hard stop, `MemorySwapMax=` controls swap, `TasksMax=` limits task count.
- `systemd.kill(5)`: `KillMode=control-group` is the default for service units; `process` and `none` are the unsafe modes.
- `systemd.service(5)`: `RuntimeMaxSec=` is a valid service timeout, but service semantics are unnecessary here.

## What Is Actually Supported

### `systemd-run --scope`

Supported and appropriate here.

- `systemd-run --scope` creates a transient scope unit instead of a transient service.
- `-p` works on both scope and service units.
- Scope units are the right abstraction when the process is launched externally and you want the whole tree in one cgroup.

Observed behavior on this host:

- `systemd-run --user --scope --quiet -p MemoryHigh=64M -p MemoryMax=96M -p MemorySwapMax=0 -p TasksMax=8 /bin/true` succeeds.
- `systemd-run --user --scope --quiet -p RuntimeMaxSec=1s /bin/sleep 2` was terminated after about 1.1s.
- A process that exceeded `MemoryMax=64M` inside a scope was killed with exit 137, which matches the expected hard-cap behavior.
- `systemd-run --user --scope --wait ...` is rejected: `--wait may not be combined with --scope`.
- `--scope` itself blocks until the command exits; `/bin/sleep 2` took about 2.01s under scope, while transient service mode returned immediately.

### Memory controls

Supported and useful.

- `MemoryHigh=` is the main throttling control. It slows the unit when memory pressure rises.
- `MemoryMax=` is the hard ceiling. If memory cannot stay under the limit, the unit enters OOM handling.
- `MemorySwapMax=0` forbids swap for the unit and removes the swap-thrash failure mode.
- `TasksMax=` is available for scope and service units and limits process fan-out.

### Time limits

Supported, but choose the right unit type.

- `RuntimeMaxSec=` exists for scope units and service units.
- For service units, `RuntimeMaxSec=` is documented in `systemd.service(5)`.
- For scope units, `RuntimeMaxSec=` is documented in `systemd.scope(5)`.
- `systemd-run --scope` does not support `--wait`, so scope is the simpler choice if the shell wrapper already needs to block on the launched job.

### Kill behavior

Important pitfall.

- `KillMode=control-group` is the default for service units and kills every remaining process in the unit cgroup.
- `KillMode=process` and `KillMode=none` are unsafe for this workload because they let descendants escape unit lifecycle management.
- For scope units, descendant cleanup comes from the scope cgroup itself. The unit is tied to the existence of processes in the scope.

## Recommendation For A 16 GB Host

Use a conservative two-tier budget:

- Prepare/render phase: `MemoryHigh=4G`, `MemoryMax=6G`, `MemorySwapMax=0`, `TasksMax=64`, `RuntimeMaxSec=30m`.
- `agy` vision phase: `MemoryHigh=8G`, `MemoryMax=10G`, `MemorySwapMax=0`, `TasksMax=128`, `RuntimeMaxSec=3h`.

Why these numbers:

- The plan target is a 16 GB host.
- The wrapper should reserve at least 6 GB for the OS, page cache, and unrelated processes.
- `MemoryHigh` should be lower than `MemoryMax` so the kernel throttles before it hard-fails.
- `MemorySwapMax=0` removes the livelock path that motivated the shim.

Do not treat the shim's `MemoryMax=18G` as a real budget for the 16 GB target. It is only a coarse fallback, and it is not a substitute for the batch supervisor's actual policy.

## Trade-Off Matrix

| Option | Performance | Complexity | Maintenance | Risk | Fit |
|---|---|---|---|---|---|
| Transient scope + memory/task/time caps | Good | Low | Low | Low | Best |
| Transient service + explicit stop choreography | Good | Medium | Medium | Medium | Only if stop semantics matter |
| Uncapped fallback | Best until it fails | Low | Low | High | Reject |

## Adoption Risk

- Scope-based containment is mature and already matches the repo's current execution model.
- The biggest operational risk is not systemd itself; it is the current uncapped fallback path.
- The current `agy` shim hardcodes `MemoryMax=18G` and only falls back to a proper scope when it can detect a parent systemd cgroup. That is acceptable as an interactive convenience, but not as the safety boundary for unattended batch mode.

## Concrete Tests For A 16 GB Host

Run these as post-change validation:

1. Probe the environment:
   - `systemd-run --user --scope --quiet -p MemoryMax=64M /bin/true`
   - Expect exit 0.
2. Validate scope resource controls:
   - `systemd-run --user --scope --quiet -p MemoryHigh=8G -p MemoryMax=10G -p MemorySwapMax=0 -p TasksMax=128 /bin/true`
   - Expect exit 0.
3. Validate timeout enforcement:
   - `systemd-run --user --scope --quiet -p RuntimeMaxSec=1s /bin/sleep 2`
   - Expect termination around 1 second.
4. Validate service timeout semantics if service mode is ever introduced:
   - `systemd-run --user --wait --quiet -p RuntimeMaxSec=1s /bin/sleep 2`
   - Expect timeout failure.
5. Validate fail-closed behavior:
   - Temporarily break the `systemd-run` probe path.
   - Batch mode should stop with an error, not run uncapped.
6. Validate memory kill path:
   - Run a small memory hog under `MemoryMax=64M`.
   - Expect kernel kill inside the unit, no swap thrash, no host-wide stall.

## Architectural Fit

This repo already has the right shape for scope-based containment:

- One `agy` session per file.
- Sequential processing.
- Deterministic workspace reuse.
- Cgroup-probe wrapper in front of the vision step.

So the right move is to tighten the existing transient scope model, not replace it with a heavier service framework.

## Limitations

- I did not run an actual 16 GB hardware canary; the numeric budget is derived from the target host class and the documented semantics of the systemd resource controls.
- I did not stress-test descendant fork bombs or task-limit saturation.
- I did not modify source, only measured current behavior and read current docs.

## Sources

- [`systemd-run(1)`](https://www.freedesktop.org/software/systemd/man/systemd-run.html)
- [`systemd.scope(5)`](https://www.freedesktop.org/software/systemd/man/systemd.scope.html)
- [`systemd.resource-control(5)`](https://www.freedesktop.org/software/systemd/man/systemd.resource-control.html)
- [`systemd.kill(5)`](https://www.freedesktop.org/software/systemd/man/systemd.kill.html)
- [`systemd.service(5)`](https://www.freedesktop.org/software/systemd/man/systemd.service.html)
- [`run-folder.sh`](/home/dung/VIBE_CODING/1.%20OTHERS/pdf-convert/run-folder.sh)
- [`agy` shim](/home/dung/.local/bin/agy)

## Uncertainties

- Whether the project wants to keep scope units only, or switch the vision step to a transient service for richer stop choreography.
- Whether the 16 GB policy should be fixed numbers or computed dynamically from `MemAvailable`.
- Whether `agy`'s hardcoded `MemoryMax=18G` should remain as an interactive fallback after the batch supervisor is hardened.

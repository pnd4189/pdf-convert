"""Refuse to run the suite while a real batch is converting.

Several tests drive systemd user units and sweep `pdfc-*` state. On 2026-08-02
the audit session ran pytest while a 106-file batch was live; the batch died
minutes later and ~19 minutes of conversion was lost. That death turned out to
have another cause, but the hazard is real and cheap to close: a suite that
touches user units must not run alongside a supervisor that owns them.

Override with PDFC_ALLOW_LIVE_BATCH=1 when you know the units are yours to break.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

# A supervisor writes its lease heartbeat continuously; anything older than this
# belongs to a run that already ended.
LEASE_STALE_SECONDS = 15 * 60


def _state_root() -> Path:
    raw = os.environ.get("PDF_STATE_ROOT")
    if raw:
        return Path(raw)
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "pdf-convert"


def _live_lease() -> str | None:
    """Return a description of a currently-running supervisor lease, if any."""
    lease_path = _state_root() / "owner-lease.json"
    try:
        lease = json.loads(lease_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(lease, dict) or lease.get("status") != "running":
        return None
    heartbeat = lease.get("heartbeat")
    if not isinstance(heartbeat, (int, float)):
        return None
    age = time.time() - heartbeat
    if age > LEASE_STALE_SECONDS:
        return None
    owner = lease.get("owner", "?")
    return f"supervisor lease '{owner}' is running (heartbeat {int(age)}s ago)"


def _live_units() -> str | None:
    """Return a description of active pdfc units, if systemd reports any."""
    try:
        listed = subprocess.run(
            ["systemctl", "--user", "list-units", "pdfc*", "--no-legend", "--plain"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    units = [line.split()[0] for line in listed.stdout.splitlines()
             if line.strip() and ".slice" not in line.split()[0]]
    return f"{len(units)} pdfc unit(s) active: {', '.join(units[:3])}" if units else None


@pytest.fixture(scope="session", autouse=True)
def refuse_to_race_a_live_batch() -> None:
    if os.environ.get("PDFC_ALLOW_LIVE_BATCH") == "1":
        return
    for reason in (_live_lease(), _live_units()):
        if reason:
            pytest.exit(
                f"Từ chối chạy test khi đang có batch sống: {reason}.\n"
                "Đợi batch xong, hoặc đặt PDFC_ALLOW_LIVE_BATCH=1 nếu chắc chắn "
                "các unit đó là của mình và có thể bị phá.",
                returncode=2,
            )

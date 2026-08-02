import json
import os

import pytest

from lib.atomic_state import StateError, read_json, transition, validate_artifact, write_json_atomic


def test_atomic_json_is_private_and_parseable(tmp_path):
    target = tmp_path / "job" / "state.json"
    write_json_atomic(target, {"status": "pending", "version": 1})
    assert read_json(target)["status"] == "pending"
    assert os.stat(target).st_mode & 0o777 == 0o600
    assert not list(target.parent.glob("*.part"))


def test_illegal_completion_regression_is_rejected():
    with pytest.raises(StateError):
        transition("complete", "running")


def test_artifact_requires_ade_sections(tmp_path):
    target = tmp_path / "out.json"
    write_json_atomic(target, {"metadata": {"schema_version": "ade_landing_ai_v1"}})
    with pytest.raises(StateError):
        validate_artifact(target, expected_schema={"ade_landing_ai_v1"})


def test_read_json_enforces_a_bounded_binary_read(tmp_path):
    target = tmp_path / "large.json"
    target.write_text(json.dumps({"payload": "x" * 32}), encoding="utf-8")
    with pytest.raises(StateError, match="byte bound"):
        read_json(target, max_bytes=8)

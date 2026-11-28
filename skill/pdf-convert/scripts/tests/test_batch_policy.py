import pytest

from lib.batch_policy import (
    CONTEXT_OUTPUT_BYTES,
    CONTEXT_PNG_BYTES,
    CONTEXT_PROMPT_BYTES,
    LARGE_FILE_BYTES,
    PolicyError,
    choose_render_profile,
    estimate_context_budget,
    page_id,
    plan_slices,
)


def test_large_file_boundary_and_contiguous_page_mapping():
    assert len(plan_slices(5, LARGE_FILE_BYTES)) == 3
    slices = plan_slices(5, LARGE_FILE_BYTES + 1)
    assert [(item.source_start, item.source_end) for item in slices] == [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5)]
    assert page_id(1) == 0
    assert page_id(5) == 4


def test_extreme_page_falls_to_150_then_fails_closed():
    profile = choose_render_profile(LARGE_FILE_BYTES + 1, 2100, 2100)
    assert profile.dpi == 150
    with pytest.raises(PolicyError):
        choose_render_profile(LARGE_FILE_BYTES + 1, 5000, 5000)


@pytest.mark.parametrize(
    ("prompt", "png", "output"),
    [
        ("x" * (CONTEXT_PROMPT_BYTES + 1), 0, 0),
        ("ok", CONTEXT_PNG_BYTES + 1, 0),
        ("ok", 0, CONTEXT_OUTPUT_BYTES + 1),
    ],
)
def test_context_limits_reject_before_launch(prompt, png, output):
    with pytest.raises(PolicyError):
        estimate_context_budget(prompt, png, output)

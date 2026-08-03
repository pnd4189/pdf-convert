"""Cell-level grounding must count data cells, not table sections.

`<t[dh][^>]*>` also matches `<thead>`, `<tbody>` and `<tfoot>` — `<th` plus
`ead>` satisfies `[^>]*>`. Those sections carry no id, so every table written
with `<thead>` was reported as one cell short of grounded. The page was correct;
the rule was wrong, so re-running the model could never clear it and each slice
burned its three attempts and failed the book. Observed on 062 and 076 on
2026-08-03: pages with 26/26 grounded cells reported as "27 ô, chỉ 26 có id".
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location("qa_sweep", SCRIPTS / "step2.75_qa_sweep.py")
qa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qa)


def counts(html: str) -> tuple[int, int]:
    """(cells found, cells carrying a grounding id) — what the QA rule compares."""
    return len(qa.TD_TAG_RE.findall(html)), len(qa.TD_WITH_ID_RE.findall(html))


GROUNDED_WITH_THEAD = """
<table id='0-1'>
  <thead><tr><th id='0-2'>Can</th><th id='0-3'>Chi</th></tr></thead>
  <tbody><tr><td id='0-4'>Giáp</td><td id='0-5'>Tý</td></tr></tbody>
</table>
"""


def test_thead_is_not_counted_as_a_data_cell():
    found, grounded = counts(GROUNDED_WITH_THEAD)
    assert found == grounded == 4, "thead/tbody are sections, not cells"


@pytest.mark.parametrize("section", ["thead", "tbody", "tfoot"])
def test_no_table_section_is_counted(section):
    html = f"<table id='0-1'><{section}><tr><td id='0-2'>x</td></tr></{section}></table>"
    found, grounded = counts(html)
    assert found == grounded == 1


def test_fully_grounded_table_passes():
    html = "<table id='0-1'><tr><th id='0-2'>H</th><td id='0-3'>v</td></tr></table>"
    found, grounded = counts(html)
    assert found == grounded == 2


def test_genuinely_missing_id_is_still_caught():
    """The rule must keep failing what it was written to catch."""
    html = "<table id='0-1'><tr><th id='0-2'>H</th><td>ungrounded</td></tr></table>"
    found, grounded = counts(html)
    assert found == 2 and grounded == 1


def test_self_closing_and_attribute_forms_still_count():
    html = ("<table id='0-1'><tr>"
            "<td id='0-2' colspan='2'>a</td>"
            "<th  id='0-3'>b</th>"
            "</tr></table>")
    found, grounded = counts(html)
    assert found == grounded == 2


def test_uppercase_tags_are_handled():
    html = "<TABLE id='0-1'><THEAD><TR><TH id='0-2'>H</TH></TR></THEAD></TABLE>"
    found, grounded = counts(html)
    assert found == grounded == 1


def test_regression_page_from_062(tmp_path):
    """Shape of the page that failed three attempts and killed the book."""
    rows = "".join(f"<tr><td id='0-{i}'>c{i}</td></tr>" for i in range(4, 30))
    html = (f"<table id='0-1'><thead><tr><th id='0-2'>Cột</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>")
    found, grounded = counts(html)
    assert found == grounded, f"{found} cells found but {grounded} grounded"

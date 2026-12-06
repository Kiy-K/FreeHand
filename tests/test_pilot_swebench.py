"""Offline tests for the validated SWE-bench runner's pure helpers."""
import importlib.util
import sys
from pathlib import Path

import pytest

PILOT = Path(__file__).resolve().parents[1] / "pilot"
if not (PILOT / "swebench.py").is_file():
    pytest.skip("the SWE-bench runner is not shipped here", allow_module_level=True)

spec = importlib.util.spec_from_file_location("pilot_swebench", PILOT / "swebench.py")
assert spec is not None and spec.loader is not None
swebench = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(PILOT))
spec.loader.exec_module(swebench)
sys.path.pop(0)


def test_parse_report_reads_every_outcome():
    text = "\n".join([
        "PASSED test_a.py::test_one",
        "FAILED test_a.py::test_two - AssertionError: boom",
        "ERROR test_a.py::test_three",
        "PASSED test_a.py::test_four[param with space]",
        "SKIPPED test_a.py::test_five",
        " 10 passed, 1 failed ",
    ])
    assert swebench.parse_report(text) == {
        "test_a.py::test_one": "PASSED",
        "test_a.py::test_two - AssertionError: boom": "FAILED",
        "test_a.py::test_three": "ERROR",
        "test_a.py::test_four[param with space]": "PASSED",
        "test_a.py::test_five": "SKIPPED",
    }


def test_outcome_for_resolves_an_id_with_a_message_suffix():
    seen = {"test_a.py::test_x[param - with dash] - AssertionError": "FAILED",
            "test_a.py::test_y": "PASSED"}
    assert swebench.outcome_for("test_a.py::test_x[param - with dash]", seen) == "FAILED"
    assert swebench.outcome_for("test_a.py::test_y", seen) == "PASSED"
    assert swebench.outcome_for("test_a.py::test_z", seen) == "missing"


def test_parse_report_ignores_prose():
    assert swebench.parse_report("no tests ran in 0.01s") == {}


def test_test_file_lists_patched_paths():
    patch = ("diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n"
             "+++ b/tests/test_x.py\n@@ -1 +1 @@\n")
    assert swebench.TEST_FILE.findall(patch) == ["tests/test_x.py"]


def test_test_file_ignores_non_diff_lines():
    assert swebench.TEST_FILE.findall("PASSED tests/test_x.py::test_one\n") == []


def test_task_prompt_carries_the_issue_and_no_hints():
    row = {"repo": "psf/requests", "problem_statement": "Binary payload fails.", "hints_text": "SECRET HINT"}
    prompt = swebench.task_prompt(row, Path("/r"), Path("/v"))
    assert "Binary payload fails." in prompt
    assert "SECRET HINT" not in prompt
    assert "/r" in prompt and "/v" in prompt


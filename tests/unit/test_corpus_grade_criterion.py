"""#1341: the corpus task's own grader is a criterion in the product chain.

What this pins
--------------
`bench/external_score.py` has always been the corpus's independent grader, and it was never
a reader in `bench/run_task.py` - only `bench/v2_leaf.py` / `bench/v2_tree.py` used it. So the
product could not answer "did something that is not this process judge these bytes?" without
the caller supplying `--external-check`.

`--corpus-task` makes it a reading of the delivery:

* a red reading takes the verdict DOWN and names what failed;
* an `unavailable` reading is NOT red (a grader that could not start must not punish a
  correct fix - #1279's rule, kept);
* a green reading only licenses a writeback when the bytes it graded are the bytes that
  would be delivered. `external_score` applies candidates with `Path.write_text`, which
  rewrites every ``\\n`` as ``\\r\\n`` on Windows, so on this platform that identity is
  FALSE and the writeback is refused with the reason named. The test below asserts the
  refusal, not the pass: the pass is what the next unit can earn once the grader writes the
  candidate's own bytes (`.scratch/1341-corpus-grader-in-chain/REPORT-1341.md` §3).

These are unit tests over the decision functions. The end-to-end readings (six arms on the
real T-16 task, both readings) are in `.scratch/1341-corpus-grader-in-chain/arms.json`.
"""
from __future__ import annotations

from pathlib import Path

from bench.run_task import (
    _corpus_line,
    _corpus_task_problem,
    _verdict,
    _writeback_eligible,
)

GREEN = {
    "ran": True, "status": "green", "passed": True, "exit": 0,
    "applied": ["cart/cart.py"], "notes": ["result: PASS"],
    "bytes_identity": {"identical_to_delivered": True, "differing": []},
}
GREEN_TEXTMODE = {
    "ran": True, "status": "green", "passed": True, "exit": 0,
    "applied": ["cart/cart.py"], "notes": ["result: PASS"],
    "bytes_identity": {"identical_to_delivered": False, "differing": ["cart/cart.py"]},
}
RED = {
    "ran": True, "status": "red", "passed": False, "exit": 1,
    "applied": ["cart/cart.py"],
    "notes": ["[tests] FAIL", "1 failed, 1 passed"],
    "report_gate": {"green": False, "failed_ids": ["tests/test_cart.py::test_x"],
                    "missing": [], "detail": "1 failed"},
    "bytes_identity": {"identical_to_delivered": False, "differing": ["cart/cart.py"]},
}
UNAVAILABLE = {
    "ran": False, "status": "unavailable", "passed": None, "exit": None,
    "notes": ["snapshot failed: no baseline"], "bytes_identity": {},
}


def test_a_red_corpus_reading_takes_the_verdict_down_and_names_the_test():
    verdict = _verdict(True, {}, corpus=RED)
    assert verdict.startswith("NOT SUCCESS")
    assert "tests/test_cart.py::test_x" in verdict
    assert "corpus contract decides" in verdict


def test_an_unavailable_reading_is_not_a_red():
    """A grader that could not run is not evidence against the delivery (#1279's rule)."""
    verdict = _verdict(True, {}, corpus=UNAVAILABLE)
    assert verdict.startswith("SUCCESS"), verdict


def test_a_green_reading_on_the_delivered_bytes_is_the_strongest_range():
    verdict = _verdict(True, {}, corpus=GREEN)
    assert verdict.startswith("SUCCESS")
    assert "the task's own grader" in verdict
    assert "byte-identical" in verdict


def test_a_green_reading_on_DIFFERENT_bytes_does_not_claim_identity():
    """The real state of this platform: the grader writes with text mode (see module doc)."""
    verdict = _verdict(True, {}, corpus=GREEN_TEXTMODE)
    assert "DIFFERENT bytes" in verdict, verdict
    assert "not an identity" in verdict
    assert "cart/cart.py" in verdict


def test_a_green_corpus_reading_on_the_delivered_bytes_licenses_a_writeback():
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate + the task's own grader)",
                                  {}, corpus=GREEN, corpus_task="bench/corpus/T-16")
    assert ok is True, why
    assert "byte-identical" in why


def test_a_green_corpus_reading_on_different_bytes_does_not_license_a_writeback():
    """This is #1341's own answer, and it is a refusal: text-mode write, so not an identity."""
    ok, why = _writeback_eligible(
        "SUCCESS (range: frozen gate + parent-held expectation)", {},
        corpus=GREEN_TEXTMODE, corpus_task="bench/corpus/T-16")
    assert ok is False
    assert "not on the bytes" in why or "not on the bytes that would be delivered" in why
    assert "cart/cart.py" in why


def test_no_corpus_task_keeps_the_old_refusal_unchanged():
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate only)", {}, corpus={})
    assert ok is False
    assert "no external oracle ran" in why


def test_a_corpus_reading_never_flips_a_red_gate_to_success():
    """The gate's own red is returned before any reading is consulted."""
    verdict = _verdict(False, {}, corpus=GREEN)
    assert verdict.startswith("NOT SUCCESS (frozen gate red")


def test_line_reports_the_reading_and_the_identity():
    line = _corpus_line(GREEN_TEXTMODE)
    assert "status=green" in line
    assert "bytes_identical=False" in line
    assert "cart/cart.py" in line


def test_line_says_what_to_do_when_no_task_was_given():
    assert "pass --corpus-task" in _corpus_line({"status": "not-configured"})


def _task(tmp_path: Path, cart: str = "x = 1\n") -> Path:
    task = tmp_path / "T-xx"
    (task / "repo" / "pkg").mkdir(parents=True)
    (task / "repo" / "pkg" / "mod.py").write_text(cart, encoding="utf-8")
    (task / "checks.py").write_text("UNTOUCHED = []\n", encoding="utf-8")
    return task


def test_a_different_repository_is_refused_rather_than_graded(tmp_path: Path):
    """A grader for one task cannot judge another tree; saying so beats a green reading."""
    task = _task(tmp_path)
    other = tmp_path / "other"
    (other / "pkg").mkdir(parents=True)
    (other / "pkg" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    problem = _corpus_task_problem(task, other)
    assert problem is not None
    assert "cannot judge another tree" in problem
    assert "pkg/mod.py" in problem


def test_the_pristine_tree_is_accepted(tmp_path: Path):
    task = _task(tmp_path)
    assert _corpus_task_problem(task, task / "repo") is None


def test_a_directory_that_is_not_a_corpus_task_is_refused(tmp_path: Path):
    plain = tmp_path / "plain"
    (plain / "repo").mkdir(parents=True)
    problem = _corpus_task_problem(plain, plain / "repo")
    assert problem is not None and "no checks.py" in problem

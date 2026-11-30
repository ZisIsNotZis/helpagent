"""#1824: the exit states, pinned one at a time (#4479 added the fifth, `4`).

Before this change bench/run_task.py:2924-2931 documented three states but produced
only three VALUES for four situations: `not-established` (the gate never produced a
reading) and `failed` (a reading disagreed) both returned 1. The population census in
`.scratch/1824-real-green/` measured that on the 289 pre-#1810 receipts: 57 failed and
31 no-reading, all on exit 1.

Every test here asserts on `exit_status` alone - the one thing a shell caller has.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bench.run_task import exit_status  # noqa: E402
from harness.gate_report import GateReport  # noqa: E402


def gate(observed=False, anomaly="", n_failed=0, n_errors=0,
         n_tests=0, process_exit=0):
    return GateReport(report_path="(scripted)", process_exit=process_exit, canary="c",
                      expected_files=("tests/test_x.py",), n_tests=n_tests,
                      n_failed=n_failed, n_errors=n_errors, passed_ids=(), failed_ids=(),
                      missing=(), observed=observed, anomaly=anomaly)


SUCCESS = "SUCCESS (range: frozen gate - the repository's own tests pass)"
INVALID = "ACCEPTANCE INVALID (range: frozen gate only - a later reader was unavailable)"
RED = "NOT SUCCESS (frozen gate red: the repository's own tests ran and do not pass: 1)"
NOREAD = ("NOT SUCCESS (frozen gate red: NO READING WAS TAKEN - the frozen gate produced "
          "no trustworthy report (report-missing))")


def test_a_pass_is_still_zero():
    assert exit_status(SUCCESS, gate(observed=True, n_tests=5)) == 0


def test_a_real_test_failure_is_still_one():
    g = gate(observed=True, anomaly="tests-failed", n_failed=1, n_tests=5, process_exit=1)
    assert exit_status(RED, g) == 1


def test_a_gate_that_took_no_reading_is_three_not_one():
    """The whole point: this used to be 1, indistinguishable from a real failure."""
    g = gate(observed=False, anomaly="report-missing", n_tests=0, process_exit=None)
    assert exit_status(NOREAD, g) == 3


def test_a_canary_missing_gate_is_also_three():
    g = gate(observed=False, anomaly="canary-missing", n_tests=1, n_errors=1)
    assert exit_status(NOREAD, g) == 3


def test_acceptance_invalid_keeps_its_its_own_code():
    """#1695 semantics untouched: the gate WAS green, a later reader was unavailable."""
    g = gate(observed=True, n_tests=5)
    assert exit_status(INVALID, g) == 2


def test_no_reading_never_reads_as_failure():
    """Guard the direction that matters: 3 must not be 1, and 1 must not be 3."""
    no_reading_gate = gate(observed=False, anomaly="report-missing")
    failed_gate = gate(observed=True, anomaly="tests-failed", n_failed=1, process_exit=1)
    assert exit_status(NOREAD, no_reading_gate) == 3
    assert exit_status(RED, failed_gate) == 1
    assert exit_status(NOREAD, no_reading_gate) != exit_status(RED, failed_gate)


def test_the_gate_governs_when_verdict_and_gate_disagree():
    """Deliberate: `gate` is the evidence, `verdict` is prose that may be older.

    If the receipt says the tests failed but its own gate block records no reading at
    all, 3 is the honest answer - a shell caller must not be told his code failed on the
    strength of a sentence whose evidence is missing. This is the #1810 lesson applied to
    the exit channel: evidence wins over the sentence about it.
    """
    assert exit_status(RED, gate(observed=False, anomaly="report-missing")) == 3


def test_a_gate_that_was_never_consulted_stays_one():
    """`gate=None` is the legacy caller. It must not claim 'no reading' about a gate
    that was never asked - that would be a new false statement in the other direction."""
    assert exit_status(RED, None) == 1


def test_the_four_states_are_pairwise_distinct():
    pairs = {
        "success": exit_status(SUCCESS, gate(observed=True)),
        "failed": exit_status(RED, gate(observed=True, anomaly="tests-failed", n_failed=1)),
        "no-reading": exit_status(NOREAD, gate(observed=False, anomaly="report-missing")),
        "invalid": exit_status(INVALID, gate(observed=True)),
    }
    assert len(set(pairs.values())) == 4, pairs
    assert pairs["failed"] != pairs["no-reading"]


# ---- #4479: the FIFTH value, for a request contradicted while the gate passed ----------
#
# The whole risk of this change is that it stops a shell caller being told the truth in a
# different way: a code that swallows a red gate, or one that fires on a reading that could
# not discriminate. Both directions are pinned below, plus the legacy-caller case.

VIOLATED = {"reading": "violated", "counts": {}, "violated": [],
            "changes_exit_code": True, "raises_exit_code_to": 4}
MET = {"reading": "satisfied", "counts": {}, "violated": [],
       "changes_exit_code": False, "raises_exit_code_to": None}
UNDECIDED = {"reading": "not-established", "counts": {}, "violated": [],
             "changes_exit_code": False, "raises_exit_code_to": None}
EMPTY = {"reading": "no-criteria", "counts": {}, "violated": [],
         "changes_exit_code": False, "raises_exit_code_to": None}


def test_a_passing_gate_with_a_violated_request_is_four_not_zero():
    assert exit_status(SUCCESS, gate(observed=True, n_tests=5), VIOLATED) == 4


def test_a_met_request_is_still_zero_the_negative_control():
    """Without this arm, a change that always returns 4 would look correct."""
    assert exit_status(SUCCESS, gate(observed=True, n_tests=5), MET) == 0


def test_an_undecidable_reading_never_raises_the_code():
    """`not-established` and `no-criteria` mean "could not read", not "read it and bad"."""
    assert exit_status(SUCCESS, gate(observed=True), UNDECIDED) == 0
    assert exit_status(SUCCESS, gate(observed=True), EMPTY) == 0


def test_the_new_code_cannot_mask_a_red_gate_or_an_absent_reading():
    """4 only ever replaces 0. Pin every other branch with a violated reading attached."""
    assert exit_status(RED, gate(observed=True, anomaly="tests-failed", n_failed=1),
                       VIOLATED) == 1
    assert exit_status(NOREAD, gate(observed=False, anomaly="report-missing"),
                       VIOLATED) == 3
    assert exit_status(INVALID, gate(observed=True), VIOLATED) == 2


def test_a_caller_that_passes_no_criterion_keeps_the_old_four_values():
    """The reversibility guarantee: omitting the reading is the pre-#4479 behaviour."""
    assert exit_status(SUCCESS, gate(observed=True)) == 0
    assert exit_status(SUCCESS, gate(observed=True), None) == 0
    assert exit_status(RED, gate(observed=True, anomaly="tests-failed", n_failed=1)) == 1


def test_four_is_a_new_value_not_a_reuse():
    codes = {exit_status(SUCCESS, gate(observed=True), MET),
             exit_status(SUCCESS, gate(observed=True), VIOLATED),
             exit_status(RED, gate(observed=True, anomaly="tests-failed", n_failed=1)),
             exit_status(NOREAD, gate(observed=False, anomaly="report-missing")),
             exit_status(INVALID, gate(observed=True))}
    assert codes == {0, 4, 1, 3, 2}, codes


@pytest.mark.parametrize("verdict", ["SUCCESS", "FAILURE BY SOMETHING ELSE ENTIRELY"])
def test_unknown_verdicts_do_not_crash(verdict):
    assert exit_status(verdict, gate()) in (0, 1, 2, 3)

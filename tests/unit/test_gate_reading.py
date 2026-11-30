"""#1787: `gate_reading` — the gate's own three-word reading, and the trap it must not fall in.

The defect this pins is not "a field is missing". It is that one sentence,
``NOT SUCCESS (frozen gate red: ...)``, was produced by two situations a consumer must
tell apart: the repository's own tests RAN and failed, and no trustworthy report was ever
produced. Before #1787 the receipt had no other place to say so (``gate.observed`` is never
persisted — measured 0/289 in #1777).

The tests below are written as a MUTANT PAIR. A test that only asserts "a green gate reads
`passed`" passes under the collapse mutant too, so it would pin nothing. Each test here
states the case the mutant gets wrong.
"""
from __future__ import annotations

import pytest

from bench.run_task import (
    _gate_red_sentence,
    _verdict,
    gate_reading,
    gate_reading_persisted,
)
from harness.gate_report import GateReport


def _gate(*, anomaly: str = "", observed: bool = True, n_tests: int = 3,
          n_failed: int = 0, n_errors: int = 0, process_exit: int = 0) -> GateReport:
    return GateReport(report_path="(scripted)", process_exit=process_exit, canary="c",
                      expected_files=("tests/test_x.py",), n_tests=n_tests,
                      n_failed=n_failed, n_errors=n_errors, passed_ids=(), failed_ids=(),
                      missing=(), observed=observed, anomaly=anomaly)


def test_a_green_gate_is_passed():
    assert gate_reading(_gate()) == "passed"


def test_an_observed_red_report_is_failed():
    """`tests-failed` is the one anomaly that IS a reading: a real report says the tests
    failed. It must convict."""
    assert gate_reading(_gate(anomaly="tests-failed", n_failed=1,
                              process_exit=1)) == "failed"


@pytest.mark.parametrize("anomaly", [
    "report-missing",        # nothing was produced at all
    "report-unparsable",
    "report-too-large",
    "no-tests",
    "canary-missing",        # the report cannot be attributed to THIS run
    "canary-failed",
    "no-expected-tests",
    "expected-tests-missing",
    "expected-test-not-passed",
    "process-exit",
])
def test_a_gate_that_took_no_reading_is_never_failed(anomaly):
    """The collapse mutant maps every non-green gate to `failed`. That would accuse the
    candidate's code of a gate the harness itself failed to run — the same shape as
    #1765's `contradicts` collapse. Every anomaly here must stay `not-established`."""
    assert gate_reading(_gate(anomaly=anomaly, n_failed=0)) == "not-established"


def test_a_tests_failed_anomaly_on_an_unobserved_report_does_not_convict():
    """Defence in depth. `tests-failed` is only ever set on an observed report, so this
    state should be unreachable; if it is ever reached, the safe reading is the one that
    does not accuse the code. A guard that convicts here would be an irreversible error."""
    assert gate_reading(_gate(anomaly="tests-failed", observed=False)) == "not-established"


def test_no_gate_at_all_does_not_convict():
    assert gate_reading(None) == "not-established"


def test_the_function_is_pure():
    """It must not mutate the report a consumer already reads."""
    gate = _gate(anomaly="tests-failed", n_failed=1, process_exit=1)
    before = dict(gate.__dict__)
    gate_reading(gate)
    assert dict(gate.__dict__) == before


def test_the_two_verdict_colliding_cases_now_differ():
    """The whole point, stated as one assertion: a gate that ran and failed, and a gate
    that never produced a report, used to share the same `verdict` sentence. They must not
    share `gate_reading`."""
    ran_and_failed = _gate(anomaly="tests-failed", n_failed=1, process_exit=1)
    never_ran = _gate(anomaly="report-missing", observed=False, n_tests=0, process_exit=0)
    assert gate_reading(ran_and_failed) != gate_reading(never_ran)
    assert gate_reading(ran_and_failed) == "failed"
    assert gate_reading(never_ran) == "not-established"


# ---------------------------------------------------------------- #1810 ---------
# The sentence itself, not only the field. #1787 gave a consumer a new key; #1810 stops
# the old sentence from asserting something the gate never found. Measured on the 289
# recorded receipts: the sentence was used 46 times and 6 of those had n_failed=0.


def test_1810_a_red_gate_that_never_produced_a_report_does_not_accuse_the_code():
    """The clean counterexample, as a unit: a correct delivery whose gate was interrupted.
    `e2e-nogate2` is this case on disk (three real tests pass when rerun outside it)."""
    gate = _gate(anomaly="report-missing", observed=False, n_tests=0, process_exit=0)
    said = _verdict(False, {}, gate=gate)
    assert said.startswith("NOT SUCCESS (frozen gate red"), said
    assert "NO READING WAS TAKEN" in said, said
    assert "do not pass" not in said, said


def test_1810_a_report_with_no_assertion_failure_is_not_called_a_failure():
    """2 of the 46 recorded receipts were `canary-missing` with n_failed=0, n_errors 1-3.
    A collection-time error is not an assertion failure; saying so must not be an
    accusation. This is the cell the parent asked to pin explicitly."""
    gate = _gate(anomaly="canary-missing", observed=True, n_failed=0)
    gate = type(gate)(**{**gate.__dict__, "n_errors": 2,
                        "failed_ids": ("tests/test_calc.py::tests.test_calc",)})
    said = _verdict(False, {}, gate=gate)
    assert said.startswith("NOT SUCCESS (frozen gate red"), said
    assert "no assertion failure" in said, said
    assert "canary-missing" in said, said
    assert "do not pass" not in said, said


def test_1810_no_branch_of_the_sentence_contradicts_gate_reading():
    """#1765's lesson, applied to my own change: the prose and the field sit on ONE
    receipt, so a sentence that says "not evidence that they fail" beside a field saying
    `failed` is the same collapse, reversed. Measured reachable on a REAL gate: a setup or
    teardown error gives anomaly='tests-failed', n_failed=0, n_errors=1 (`error_only_real2.py`)."""
    shapes = [
        _gate(anomaly="tests-failed", n_failed=1, process_exit=1),
        _gate(anomaly="tests-failed", n_failed=0, n_errors=1, process_exit=1),
        _gate(anomaly="report-missing", observed=False, n_tests=0, process_exit=4),
        _gate(anomaly="canary-missing", observed=True, n_failed=0),
    ]
    for g in shapes:
        said = _verdict(False, {}, gate=g)
        reading = gate_reading(g)
        if reading == "failed":
            # must read as a failed gate, not as "no evidence about the code"
            assert "NOT SUCCESS" in said
            assert "is not evidence that they fail" not in said, (said, g.anomaly)
            assert "did not pass the gate" in said or "do not pass" in said, said
        else:
            assert "NO READING WAS TAKEN" in said or "no assertion failure" in said, said
            # #1810 review: the OTHER direction, which my first revision failed. When the
            # field says not-established the prose must not read as a failed gate. This
            # caught `canary-missing` (structural anomaly, observed=True, gate_reading
            # not-established) still saying "the delivery did not pass the gate".
            assert "did not pass the gate" not in said, (said, g.anomaly, reading)
            assert "do not pass" not in said, (said, g.anomaly, reading)


def test_1810_a_failure_the_gate_could_not_attribute_does_not_contradict_the_field():
    """#1810 review, found after delivery. `evaluate_gate` sets n_failed at :368 but checks
    the canary at :373 BEFORE failed_ids at :381, so a report with a real failure and no
    canary yields anomaly='canary-missing', observed=True, n_failed=1. The prose used to
    say "ran and do not pass" while the field beside it said not-established. The facts
    stay in the sentence; the sentence must not charge the code the field does not."""
    gate = _gate(anomaly="canary-missing", observed=True, n_failed=1, n_errors=0, n_tests=2)
    said = _verdict(False, {}, gate=gate)
    reading = gate_reading(gate)
    assert reading == "not-established", reading          # pins the FIELD, unchanged
    assert said.startswith("NOT SUCCESS (frozen gate red"), said
    assert "1 assertion failure(s)" in said, said         # the facts are not hidden
    assert "did not pass the gate" not in said, said
    assert "do not pass" not in said, said
    assert "not-established" in said, (said, reading)


def test_1810_a_real_assertion_failure_still_accuses_by_name_and_count():
    gate = _gate(anomaly="tests-failed", n_failed=2, process_exit=1)
    said = _verdict(False, {}, gate=gate)
    assert said.startswith("NOT SUCCESS (frozen gate red"), said
    assert "ran and do not pass" in said, said
    assert "2 assertion failure(s)" in said, said


def test_1810_the_three_cases_are_three_distinct_sentences():
    """If any two collided, the change would have bought nothing."""
    ran = _verdict(False, {}, gate=_gate(anomaly="tests-failed", n_failed=1, process_exit=1))
    unread = _verdict(False, {}, gate=_gate(anomaly="report-missing", observed=False,
                                           n_tests=0, process_exit=0))
    collected = _verdict(False, {}, gate=_gate(anomaly="canary-missing", observed=True,
                                              n_failed=0))
    assert len({ran, unread, collected}) == 3, (ran, unread, collected)


def test_1810_without_a_gate_the_old_sentence_is_byte_identical():
    """Every pre-existing caller passes no gate. Their sentence must not move."""
    assert _verdict(False, {}) == _gate_red_sentence(None)
    assert _verdict(False, {}) == (
        "NOT SUCCESS (frozen gate red: the repository's own tests do not pass)")


def test_1810_a_red_gate_still_never_claims_success_or_a_range():
    """The change is in the clause, not the verdict level: writeback keys off the prefix."""
    for gate in (_gate(anomaly="report-missing", observed=False, n_tests=0, process_exit=0),
                 _gate(anomaly="canary-missing", observed=True, n_failed=0),
                 _gate(anomaly="tests-failed", n_failed=1, process_exit=1)):
        said = _verdict(False, {}, gate=gate)
        assert said.startswith("NOT SUCCESS"), said
        assert "range:" not in said, said


# ---- the persisted block: recomputable, and refusing to guess when it is not


def _persisted(**kw):
    base = {"green": False, "anomaly": "", "n_tests": 3, "n_failed": 0, "n_errors": 0,
            "process_exit": 0, "detail": "", "failed_ids": [], "missing": [],
            "expected_files": ["tests/test_x.py"], "observed": True}
    base.update(kw)
    return base


def test_1810_the_persisted_block_recomputes_failed_from_bytes_alone():
    """#1787 measured 0 `failed` from receipt bytes because `observed` was never written."""
    assert gate_reading_persisted(_persisted(anomaly="tests-failed", n_failed=1,
                                             process_exit=1)) == "failed"
    assert gate_reading_persisted(_persisted(green=True)) == "passed"
    assert gate_reading_persisted(_persisted(anomaly="report-missing",
                                             observed=False)) == "not-established"


def test_1810_an_old_receipt_refuses_to_be_recomputed_rather_than_read_as_not_established():
    """A pre-#1810 receipt has no `observed`. Returning `not-established` there is a
    silent wrong answer (it would hide every real failure); raising says so."""
    old = _persisted(anomaly="tests-failed", n_failed=1, process_exit=1)
    del old["observed"]
    import pytest as _pytest
    with _pytest.raises(ValueError) as exc:
        gate_reading_persisted(old)
    assert "gate.observed" in str(exc.value)


def test_1810_recompute_agrees_with_the_live_field_on_every_shape():
    """The two entry points must never disagree: the writer computes one, the reader the
    other, and a mismatch would make the receipt's own field untrustworthy."""
    shapes = [
        dict(green=True),
        dict(anomaly="tests-failed", n_failed=3, process_exit=1),
        dict(anomaly="report-missing", observed=False, n_tests=0),
        dict(anomaly="canary-missing", n_failed=0),
        dict(anomaly="no-tests", observed=False, n_tests=0),
    ]
    for kw in shapes:
        live_kw = {k: v for k, v in kw.items() if k != "green"}
        live = _gate(**live_kw)          # `green` is derived: it is True iff anomaly == ""
        blob = _persisted(**kw)
        assert gate_reading(live) == gate_reading_persisted(blob), kw

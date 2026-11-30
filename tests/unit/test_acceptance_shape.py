"""#1695: "the checker could not run" is its own state, not a silent "not applicable".

Before this, `_verdict` fell through every branch for an `unavailable` reading and reported
`SUCCESS (range: frozen gate + the task's own grader)`. A repository the behavioural readers
gave up on was therefore reported as accepted, with no line saying that the behaviour was
never measured. That is the one confusion a verdict must not permit.

Three states now, and they must stay distinct:

* `SUCCESS`             - at least one reading of the delivery ran and nothing disagreed;
* `ACCEPTANCE INVALID`  - the repository's own tests pass, but a check that was ATTEMPTED could
                          not be taken, so this run does not establish that the behaviour was
                          measured. Not a pass; not evidence against the delivery either, so a
                          correct fix is never punished (#1279's rule, kept);
* `NOT SUCCESS`         - a reading ran and disagreed. A disagreement always outranks an unread
                          check, because the disagreement is evidence and the skip is not.

The distinction is a classifier over reason strings the product ALREADY emits
(`_undrivable_reason`, `_run_default_shape`, `_run_corpus_grade`, `_run_scenario`); it adds no
reader. An unclassified reason falls back to `caller-cannot`, i.e. the side that does NOT
invalidate, so this cannot become a false-red machine.
"""
from __future__ import annotations

import pytest

from bench.run_task import (
    _acceptance_causes,
    _acceptance_shape,
    _classify_unread,
    _undrivable_reason,
    _verdict,
    _writeback_eligible,
)

#: The two reason families, each taken from a path this product really produces.
CANNOT_RUN = [
    "the repository ships a conftest.py",
    "tests/test_service.py: import: ModuleNotFoundError: No module named 'orders._native'",
    "tests/test_x.py does not parse (invalid syntax)",
    "tests/test_x.py could not be read (PermissionError)",
    "the driver did not finish: TimeoutExpired: 180",
    "the corpus grader could not run: ValueError: no baseline",
    "the task's scenario is not a file: /tmp/nope.py",
]
CALLER_CANNOT = [
    "tests/test_store.py::test_valid_file_loads needs parameters an ordinary caller cannot "
    "supply (tmp_path)",
    "tests/test_service.py imports pytest",
    "no test functions in tests/test_x.py",
    "the repository has no test file pytest would collect",
]


@pytest.mark.parametrize("reason", CANNOT_RUN)
def test_a_checker_that_could_not_run_is_classified_as_such(reason: str) -> None:
    assert _classify_unread(reason) == "cannot-run"


@pytest.mark.parametrize("reason", CALLER_CANNOT)
def test_a_limit_of_the_caller_is_not_a_broken_checker(reason: str) -> None:
    """A fixture the caller cannot supply is a property of the tests, not a defect of the
    reading. Treating it as `cannot-run` would invalidate every fixture-based task."""
    assert _classify_unread(reason) == "caller-cannot"


def test_an_unrecognised_reason_does_not_invalidate() -> None:
    """The conservative default matters: a new reason string added later must not start
    turning correct fixes into invalid acceptances without anyone deciding that."""
    assert _classify_unread("something nobody has classified yet") == "caller-cannot"
    assert _classify_unread("") == "caller-cannot"


def _neutral(why: str) -> dict:
    return {"status": "unavailable", "why": why, "files": ["tests/test_x.py"],
            "skipped": {"tests/test_x.py": why}}


def test_a_conftest_repository_is_invalid_not_successful() -> None:
    reading = _neutral("the repository ships a conftest.py")
    verdict = _verdict(True, {}, {}, {"intact": True}, reading)
    assert verdict.startswith("ACCEPTANCE INVALID"), verdict
    assert "conftest" in verdict
    assert "not a check that did not apply" in verdict


def test_a_fixture_repository_stays_successful() -> None:
    """The false-red control: this shape is four of our thirty-five corpus tasks."""
    reading = _neutral("tests/test_x.py::test_y needs parameters an ordinary caller cannot "
                       "supply (tmp_path)")
    verdict = _verdict(True, {}, {}, {"intact": True}, reading)
    assert verdict.startswith("SUCCESS"), verdict


def test_a_red_gate_is_untouched() -> None:
    reading = _neutral("the repository ships a conftest.py")
    assert _verdict(False, {}, {}, {"intact": True}, reading).startswith(
        "NOT SUCCESS (frozen gate red")


def test_a_real_disagreement_outranks_an_unread_check() -> None:
    """Evidence beats a skip: a delivery that a reading actually rejected must not be
    laundered into 'we could not tell'."""
    unread = _neutral("the repository ships a conftest.py")
    red = {"status": "red", "failed_files": ["tests/test_x.py"]}
    verdict = _verdict(True, {}, None, {"intact": True}, unread, red, None, None, None)
    assert verdict.startswith("NOT SUCCESS"), verdict
    assert "caller-held expectation" in verdict


def test_the_legacy_shape_restores_the_old_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without this switch I could not say which step moved the verdict."""
    reading = _neutral("the repository ships a conftest.py")
    monkeypatch.setenv("HELPAGENT_ACCEPTANCE_SHAPE", "legacy")
    assert _acceptance_shape() == "legacy"
    assert _verdict(True, {}, {}, {"intact": True}, reading).startswith("SUCCESS")
    monkeypatch.delenv("HELPAGENT_ACCEPTANCE_SHAPE")
    assert _acceptance_shape() == "classified"
    assert _verdict(True, {}, {}, {"intact": True}, reading).startswith("ACCEPTANCE INVALID")


def test_an_invalid_acceptance_cannot_license_a_writeback() -> None:
    """The new state must not be an easier door to delivery than the old one."""
    reading = _neutral("the repository ships a conftest.py")
    verdict = _verdict(True, {}, {}, {"intact": True}, reading)
    corpus_green = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    ok, why = _writeback_eligible(verdict, {"ran": True, "green": True}, {"intact": True},
                                  None, corpus_green, "bench/corpus/T-x", None, None)
    assert ok is False
    assert "ACCEPTANCE INVALID" in why


def test_the_causes_are_named_not_counted() -> None:
    """A count would not tell a reader which check was missing."""
    reading = _neutral("the repository ships a conftest.py")
    causes = _acceptance_causes(reading, None, None, None)
    assert causes and causes[0]["reader"] == "neutral caller"
    assert "conftest" in causes[0]["why"]


def test_two_readers_with_the_same_cause_are_named_separately() -> None:
    reading = _neutral("the repository ships a conftest.py")
    causes = _acceptance_causes(reading, reading, None, None)
    assert {c["reader"] for c in causes} == {"neutral caller", "caller-held reading"}


def test_duplicate_causes_are_reported_once() -> None:
    """The same skip reaches the classifier through `skipped` and through `readings`; counting
    it twice would inflate the named causes and hide how much was actually unread."""
    why = "the repository ships a conftest.py"
    reading = {"status": "unavailable", "skipped": {"tests/test_x.py": why},
               "readings": [{"rel": "tests/test_x.py", "status": "unavailable", "why": why}]}
    causes = _acceptance_causes(reading, None, None, None)
    assert len(causes) == 1


def test_a_conftest_repository_is_really_undrivable(tmp_path) -> None:
    """The arm rests on the product's own predicate; if that changes, this unit's reading of
    'cannot run' changes with it, so it is asserted here rather than assumed."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    (repo / "tests" / "test_x.py").write_text("def test_a():\n    assert True\n",
                                              encoding="utf-8")
    assert _undrivable_reason(repo, "tests/test_x.py") == "the repository ships a conftest.py"
    assert _undrivable_reason(repo, "tests/test_x.py",
                              pytest_import="allows") == "the repository ships a conftest.py"

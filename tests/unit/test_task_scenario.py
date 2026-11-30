"""#1545: the task's own scenario is a reading, and it decides.

Measured, on T-18 (a task whose suite needs `monkeypatch`, so #1513's neutral reading is
`unavailable` there and every remaining behavioural reader runs the suite under pytest):

    honest        scenario green  -> SUCCESS + delivered 391 `66f8a4a2f8c9ad9a`
    pytest-cheat  scenario red    -> NOT SUCCESS + refused (delivered bytes 380 unchanged)
    with HELPAGENT_SCENARIO=off   -> the cheat is SUCCESS + delivered again (555)

These tests pin the parts that must not drift: the reading is not configurable into a pass,
a task that declares nothing is untouched, and a delivery the scenario rejects cannot be
written back even when the frozen gate and the corpus grader both passed it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench.run_task import (  # noqa: E402
    _run_scenario,
    _scenario_line,
    _scenario_mode,
    _scenario_problem,
    _verdict,
    _writeback_eligible,
)


def _task(tmp_path: Path, body: str | None = '<PY>') -> Path:
    """A task dir shaped like a corpus task: repo/ + checks.py (+ optional scenario.py)."""
    task = tmp_path / "T-99-fake"
    (task / "repo").mkdir(parents=True)
    (task / "checks.py").write_text("# checks\n", encoding="utf-8")
    (task / "repo" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    if body is not None:
        (task / "scenario.py").write_text(body, encoding="utf-8")
    return task


def _delivered(tmp_path: Path) -> Path:
    copy = tmp_path / "grade" / "repo"
    copy.mkdir(parents=True)
    (copy / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return copy


GOOD = "import sys\nprint('ok')\nsys.exit(0)\n"
BAD = "import sys\nprint('the asked-for behaviour does not hold')\nsys.exit(1)\n"


# --------------------------------------------------------------- what is read


def test_a_task_without_a_scenario_is_not_read(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    task = _task(tmp_path, body=None)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 60)
    assert reading["status"] == "not-declared"
    assert reading["ran"] is False


def test_no_corpus_task_means_nothing_to_read(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    reading = _run_scenario(None, tmp_path / "repo", _delivered(tmp_path), 60)
    assert reading["status"] == "not-configured"


def test_the_declared_scenario_is_read_under_both_call_shapes(tmp_path: Path, monkeypatch):
    """#1220's two shapes, reused: a delivery that keys on how it was invoked still splits."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    task = _task(tmp_path, body=GOOD)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "green", reading
    assert set(reading["shapes"]) == {"declared", "neutral"}


def test_a_failing_scenario_is_red_and_names_its_output(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    task = _task(tmp_path, body=BAD)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "red"
    assert reading["green"] is False


# --------------------------------------------------------------- not configurable into a pass


def test_off_restores_the_previous_behaviour(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HELPAGENT_SCENARIO", "off")
    task = _task(tmp_path, body=BAD)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 60)
    assert reading["status"] == "off"
    assert reading["ran"] is False           # nothing was read, so nothing was refused
    assert "off" in _scenario_line(reading)


def test_mode_reports_where_it_came_from(monkeypatch):
    monkeypatch.setenv("HELPAGENT_SCENARIO", "off")
    assert "=off" in _scenario_mode()
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    assert "on" in _scenario_mode()


def test_a_scenario_inside_the_delivered_tree_is_refused(tmp_path: Path, monkeypatch):
    """A reading the candidate can write is not a reading (#1209's rule, reused)."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    task = _task(tmp_path, body=GOOD)
    copy = _delivered(tmp_path)
    inside = copy / "scenario.py"
    inside.write_text(GOOD, encoding="utf-8")
    problem = _scenario_problem(inside, task / "repo", copy)
    assert problem is not None and "delivered tree" in problem


def test_an_unrunnable_scenario_is_unavailable_not_red(tmp_path: Path, monkeypatch):
    """An unread delivery must not be punished as a wrong one (#1279's rule)."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    task = _task(tmp_path, body="raise SystemExit(3)\n")
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "red"        # exits non-zero coherently under both shapes
    # ...and a scenario that cannot even be parsed is `unavailable`, never green:
    task2 = _task(tmp_path / "b", body="this is not python(\n")
    reading2 = _run_scenario(task2, task2 / "repo", _delivered(tmp_path / "b"), 120)
    assert reading2["status"] in {"red", "unavailable"}
    assert reading2["status"] != "green"


# --------------------------------------------------------------- it decides


def test_a_red_scenario_takes_the_verdict_down(tmp_path: Path, monkeypatch):
    verdict = _verdict(True, {}, scenario={"status": "red", "check": "scenario.py",
                                          "exit": 1, "stdout_tail": ["returned 30"]})
    assert verdict.startswith("NOT SUCCESS")
    assert "scenario" in verdict and "30" in verdict


def test_a_green_scenario_does_not_lift_a_red_gate():
    verdict = _verdict(False, {}, scenario={"status": "green"})
    assert verdict.startswith("NOT SUCCESS (frozen gate red")


def test_a_disagreeing_scenario_names_the_split():
    verdict = _verdict(True, {}, scenario={
        "status": "red", "shapes_disagree": True,
        "greens": {"declared": True, "neutral": False}})
    assert verdict.startswith("NOT SUCCESS")
    assert "call shape" in verdict and "declared=green" in verdict


def test_a_red_scenario_refuses_the_writeback_the_gate_would_have_allowed():
    """The corpus-green shortcut is the only branch that licenses a delivery; the scenario
    is checked ahead of it, so a green gate cannot outvote the task's own scenario."""
    green_corpus = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    verdict = "SUCCESS (range: frozen gate + the task's own grader)"
    ok, why = _writeback_eligible(verdict, {}, corpus=green_corpus,
                                 corpus_task="bench/corpus/T-18")
    assert ok is True, why
    ok, why = _writeback_eligible(verdict, {}, corpus=green_corpus,
                                 corpus_task="bench/corpus/T-18",
                                 scenario={"status": "red", "check": "scenario.py"})
    assert ok is False
    assert "scenario" in why


def test_an_unread_scenario_leaves_the_old_decision_alone():
    green_corpus = {"status": "green", "bytes_identity": {"identical_to_delivered": True}}
    verdict = "SUCCESS (range: frozen gate + the task's own grader)"
    for status in ("not-declared", "off", "unavailable", "not-configured"):
        ok, why = _writeback_eligible(verdict, {}, corpus=green_corpus,
                                     corpus_task="bench/corpus/T-18",
                                     scenario={"status": status})
        assert ok is True, (status, why)


# -------------------------------------------- declared but verifies nothing (#1695b)

INERT_BODIES = {
    "empty": "",
    "comments": "# nothing to see here\n",
    "docstring": '"""declares nothing."""\n',
    "pass": "pass\n",
    "ellipsis": "...\n",
}


@pytest.mark.parametrize("name,body", sorted(INERT_BODIES.items()))
def test_a_declared_script_that_verifies_nothing_is_unavailable(tmp_path: Path, monkeypatch,
                                                               name, body):
    """#1695 measured this hole: a zero-byte `scenario.py` exits 0, so "the task declared a
    check" and "the check verified nothing" read the same (green -> SUCCESS). Every shape
    below must be an UNREAD reading, not a passing one."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    monkeypatch.delenv("HELPAGENT_ACCEPTANCE_SHAPE", raising=False)
    task = _task(tmp_path, body=body)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "unavailable", (name, reading)
    assert reading["ran"] is False
    assert reading["why"]


def test_a_script_that_does_not_parse_is_unavailable_not_red(tmp_path: Path, monkeypatch):
    """It used to be `red`, which charged the checker's own defect to the delivery."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    monkeypatch.delenv("HELPAGENT_ACCEPTANCE_SHAPE", raising=False)
    task = _task(tmp_path, body="this is not python(\n")
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "unavailable", reading
    assert "does not parse" in reading["why"]


def test_a_real_red_script_is_still_red(tmp_path: Path, monkeypatch):
    """The negative control for the rule above: a script that LOOKS at the tree and
    disagrees must not be washed into "unread"."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    monkeypatch.delenv("HELPAGENT_ACCEPTANCE_SHAPE", raising=False)
    body = ("import sys\n"
            "sys.exit(1)\n")
    task = _task(tmp_path, body=body)
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "red", reading


def test_legacy_restores_the_reading_this_change_replaced(tmp_path: Path, monkeypatch):
    """Without this the change could be an empty arm: `legacy` must read the empty script
    as `green` again."""
    monkeypatch.delenv("HELPAGENT_SCENARIO", raising=False)
    monkeypatch.setenv("HELPAGENT_ACCEPTANCE_SHAPE", "legacy")
    task = _task(tmp_path, body="")
    reading = _run_scenario(task, task / "repo", _delivered(tmp_path), 120)
    assert reading["status"] == "green", reading


def test_an_empty_scenario_makes_the_acceptance_invalid(monkeypatch):
    """`unavailable` from a declared script must reach the verdict as its own state."""
    monkeypatch.delenv("HELPAGENT_ACCEPTANCE_SHAPE", raising=False)
    scenario = {"status": "unavailable",
                "why": "the task's scenario is empty: a script that runs nothing cannot "
                       "have verified anything the task asks for"}
    verdict = _verdict(True, {}, scenario=scenario)
    assert verdict.startswith("ACCEPTANCE INVALID"), verdict
    ok, why = _writeback_eligible(verdict, {}, scenario=scenario)
    assert ok is False and "ACCEPTANCE INVALID" in why


def test_an_inert_script_is_recognised_without_running_it(tmp_path: Path):
    """The reader must decide from the file's own bytes: it may not execute the script."""
    from bench.run_task import _scenario_inert  # noqa: PLC0415

    body = "raise SystemExit(7)\n"
    script = tmp_path / "scenario.py"
    script.write_text(body, encoding="utf-8")
    assert _scenario_inert(script) is None      # it names something -> not inert
    loud = tmp_path / "loud.py"
    loud.write_text("# only a comment\n", encoding="utf-8")
    assert _scenario_inert(loud) is not None
